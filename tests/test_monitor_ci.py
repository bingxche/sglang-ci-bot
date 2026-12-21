import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import monitor_ci  # noqa: E402


def _jobs_response(jobs: list[dict], total_count: int = 130) -> Mock:
    response = Mock()
    response.json.return_value = {"total_count": total_count, "jobs": jobs}
    return response


def _analysis(job_id: int, text: str, job_name: str = "test-job") -> dict:
    if text.strip():
        text = f"### Commit Info\n{text}\n\n" + "Evidence-backed detail. " * 12
    return {
        "run_url": "https://example.test/old-run",
        "job_name": job_name,
        "job_id": job_id,
        "head_sha": "old-sha",
        "started_at": "2026-09-15T20:00:00Z",
        "failed_steps": ["old-step"],
        "analysis": text,
    }


class PriorAnalysisIndexTests(unittest.TestCase):
    def test_prior_index_is_workflow_scoped_and_latest_valid_entry_wins(self):
        failed = _analysis(106, "placeholder")
        failed["analysis"] = "agent timed out " + "x" * 300
        recovered_failure = monitor_ci.parse_job_analyses_from_comment(
            monitor_ci._render_per_job_block(failed)
        )
        self.assertEqual(len(recovered_failure), 1)
        self.assertTrue(
            recovered_failure[0]["analysis"].lower().startswith(
                "**analysis did not complete.**"
            )
        )

        state = {
            "daily_comments": {
                "2026-09-13": {
                    "workflows": {
                        "target.yml": {
                            "job_analyses": [
                                _analysis(101, "older"),
                                _analysis(102, "   "),
                                *recovered_failure,
                            ],
                        },
                    },
                },
                "2026-09-14": {
                    "workflows": {
                        "target.yml": {
                            "job_analyses": [
                                _analysis(101, "newer"),
                                _analysis(103, "reusable"),
                            ],
                        },
                        "other.yml": {
                            "job_analyses": [_analysis(104, "wrong workflow")],
                        },
                    },
                },
                "2026-09-15": {
                    "workflows": {
                        "target.yml": {
                            "job_analyses": [_analysis(105, "current day")],
                        },
                    },
                },
            },
        }

        reusable = monitor_ci.get_prior_analyses_by_job_id(
            state, "target.yml", "2026-09-15",
        )

        self.assertEqual(set(reusable), {101, 103})
        self.assertIn("newer", reusable[101]["analysis"])


class MonitorWorkflowReuseTests(unittest.TestCase):
    def setUp(self):
        self.run = {
            "id": 9001,
            "html_url": "https://example.test/current-run",
            "head_sha": "current-sha",
            "status": "completed",
            "conclusion": "failure",
        }
        self.reused_job = {
            "id": 101,
            "name": "same-name",
            "started_at": "2026-09-16T01:00:00Z",
            "steps": [{"name": "current-step", "conclusion": "failure"}],
        }
        self.fresh_job = {
            "id": 202,
            "name": "same-name",
            "started_at": "2026-09-16T02:00:00Z",
            "steps": [{"name": "fresh-step", "conclusion": "failure"}],
        }

    @patch.object(monitor_ci, "remove_agent_worktree")
    @patch.object(monitor_ci, "create_agent_worktree")
    @patch.object(monitor_ci, "analyze_job_with_agent")
    @patch.object(monitor_ci, "get_failed_jobs")
    @patch.object(monitor_ci, "get_workflow_runs")
    def test_reuses_exact_job_id_and_analyzes_only_cache_miss(
        self,
        get_runs,
        get_jobs,
        analyze,
        create_worktree,
        remove_worktree,
    ):
        get_runs.return_value = [self.run]
        get_jobs.return_value = [self.reused_job, self.fresh_job]
        create_worktree.return_value = Path("/tmp/fresh-worktree")
        analyze.return_value = {
            **_analysis(202, "fresh analysis"),
            "run_url": self.run["html_url"],
            "head_sha": self.run["head_sha"],
        }
        reusable = {
            101: _analysis(101, "cached analysis"),
            303: _analysis(303, "same name, different ID", job_name="same-name"),
            999: _analysis(999, "not in current lookup"),
        }

        analyses, job_ids, pending = monitor_ci.monitor_workflow(
            "token",
            "target.yml",
            reusable_job_analyses=reusable,
            use_agent=True,
            agent_repo_path=Path("/workspace/sglang"),
        )

        self.assertEqual({item["job_id"] for item in analyses}, {101, 202})
        self.assertEqual(set(job_ids), {101, 202})
        self.assertEqual(pending, [])
        cached = next(item for item in analyses if item["job_id"] == 101)
        self.assertIn("cached analysis", cached["analysis"])
        self.assertEqual(cached["run_url"], self.run["html_url"])
        self.assertEqual(cached["head_sha"], "current-sha")
        self.assertEqual(cached["failed_steps"], ["current-step"])
        self.assertEqual(reusable[101]["run_url"], "https://example.test/old-run")
        analyze.assert_called_once()
        self.assertEqual(analyze.call_args.args[0]["id"], 202)
        create_worktree.assert_called_once_with(
            202, head_sha="current-sha", source=Path("/workspace/sglang"),
        )
        remove_worktree.assert_called_once_with(
            Path("/tmp/fresh-worktree"), Path("/workspace/sglang"),
        )

    @patch.object(monitor_ci, "analyze_job_with_agent")
    @patch.object(monitor_ci, "get_failed_jobs")
    @patch.object(monitor_ci, "get_workflow_runs")
    def test_today_processed_id_takes_precedence_over_prior_cache(
        self, get_runs, get_jobs, analyze,
    ):
        get_runs.return_value = [self.run]
        get_jobs.return_value = [self.reused_job]

        analyses, job_ids, pending = monitor_ci.monitor_workflow(
            "token",
            "target.yml",
            processed_job_ids={101},
            reusable_job_analyses={101: _analysis(101, "cached analysis")},
            use_agent=True,
            agent_repo_path=Path("/workspace/sglang"),
        )

        self.assertEqual(analyses, [])
        self.assertEqual(job_ids, [])
        self.assertEqual(pending, [])
        analyze.assert_not_called()


    @patch.object(monitor_ci.auto_rerun, "consider_run")
    @patch.object(monitor_ci, "analyze_job_with_agent")
    @patch.object(monitor_ci, "get_failed_jobs")
    @patch.object(monitor_ci, "get_workflow_runs")
    def test_auto_rerun_sees_already_processed_jobs_but_not_gates(
        self, get_runs, get_jobs, analyze, consider,
    ):
        gate = {"id": 303, "name": "pr-test-amd-finish", "steps": []}
        get_runs.return_value = [self.run]
        get_jobs.return_value = [self.reused_job, gate]
        records: dict = {}

        monitor_ci.monitor_workflow(
            "token",
            "target.yml",
            processed_job_ids={101},
            use_agent=True,
            agent_repo_path=Path("/workspace/sglang"),
            auto_rerun_records=records,
            auto_rerun_mode="on",
            rerun_token="rerun-token",
        )

        consider.assert_called_once_with(
            "token", self.run, [self.reused_job], "target.yml", records,
            "on", "rerun-token",
        )
        analyze.assert_not_called()

    @patch.object(monitor_ci, "get_pending_job_info")
    @patch.object(monitor_ci.auto_rerun, "consider_run")
    @patch.object(monitor_ci, "analyze_job_with_agent")
    @patch.object(monitor_ci, "get_failed_jobs")
    @patch.object(monitor_ci, "get_workflow_runs")
    def test_without_analyses_only_the_reruns_and_the_jobs_still_running_are_read(
        self, get_runs, get_jobs, analyze, consider, pending,
    ):
        running = {**self.run, "id": 2, "status": "in_progress", "html_url": "https://example.test/run/2"}
        get_runs.return_value = [self.run, running]
        get_jobs.return_value = [self.reused_job]
        pending.return_value = {"count": 2, "run_id": 2}
        records: dict = {}

        out = monitor_ci.monitor_workflow(
            "token", "target.yml", use_agent=True, agent_repo_path=Path("/workspace/sglang"),
            auto_rerun_records=records, auto_rerun_mode="on", rerun_token="t", analyze=False,
        )

        self.assertEqual(out, ([], [], [{"count": 2, "run_id": 2}]))  # the report from the ledger says what still runs
        self.assertEqual(consider.call_count, 2)  # every run's failed jobs
        analyze.assert_not_called()
        pending.assert_called_once_with("token", 2, monitor_ci.REPO)
        # Nothing it could re-run (another repo's, or AUTO_RERUN=off): only what still runs is read.
        get_jobs.reset_mock()
        for workflow, kept in (("sgl-project/sgl-amd-mono/nightly-amd.yml", records), ("target.yml", None)):
            self.assertEqual(monitor_ci.monitor_workflow("token", workflow, auto_rerun_records=kept, analyze=False),
                             ([], [], [{"count": 2, "run_id": 2}]))
        get_jobs.assert_not_called()

    @patch.object(monitor_ci.auto_rerun, "consider_run")
    @patch.object(monitor_ci, "get_failed_jobs")
    @patch.object(monitor_ci, "get_workflow_runs")
    def test_auto_rerun_is_off_by_default(self, get_runs, get_jobs, consider):
        get_runs.return_value = [self.run]
        get_jobs.return_value = [self.reused_job]

        monitor_ci.monitor_workflow(
            "token", "target.yml", processed_job_ids={101}, use_agent=False,
        )

        consider.assert_not_called()


class RunJobsPaginationTests(unittest.TestCase):
    def test_get_failed_jobs_includes_failure_from_second_page(self):
        first_page = [
            {"id": job_id, "status": "completed", "conclusion": "success"}
            for job_id in range(1, 101)
        ]
        second_page = [
            {"id": job_id, "status": "completed", "conclusion": "success"}
            for job_id in range(101, 130)
        ] + [{"id": 130, "status": "completed", "conclusion": "failure"}]
        responses = [
            _jobs_response(first_page),
            _jobs_response(second_page),
        ]

        with patch("utils.requests.get", side_effect=responses) as get_jobs_request:
            failed = monitor_ci.get_failed_jobs("token", 9003)

        self.assertEqual([job["id"] for job in failed], [130])
        self.assertEqual(get_jobs_request.call_count, 2)
        self.assertEqual(
            [call.kwargs["params"] for call in get_jobs_request.call_args_list],
            [
                {"filter": "latest", "per_page": 100, "page": 1},
                {"filter": "latest", "per_page": 100, "page": 2},
            ],
        )
        for response in responses:
            response.raise_for_status.assert_called_once_with()

    def test_get_run_jobs_deduplicates_ids_if_pages_shift(self):
        first_page = [
            {"id": job_id, "status": "completed", "conclusion": "success"}
            for job_id in range(1, 101)
        ]
        second_page = [first_page[-1]] + [
            {"id": job_id, "status": "completed", "conclusion": "success"}
            for job_id in range(101, 130)
        ]

        with patch(
            "utils.requests.get",
            side_effect=[
                _jobs_response(first_page, total_count=129),
                _jobs_response(second_page, total_count=129),
            ],
        ):
            jobs = monitor_ci.get_run_jobs("token", 9005)

        self.assertEqual(len(jobs), 129)
        self.assertEqual(len({job["id"] for job in jobs}), 129)

    def test_get_pending_job_info_counts_running_job_from_second_page(self):
        first_page = [
            {"id": job_id, "status": "completed", "conclusion": "success"}
            for job_id in range(1, 101)
        ]
        second_page = [
            {"id": job_id, "status": "completed", "conclusion": "success"}
            for job_id in range(101, 130)
        ] + [{"id": 130, "status": "in_progress", "conclusion": None}]
        responses = [
            _jobs_response(first_page),
            _jobs_response(second_page),
        ]

        with patch("utils.requests.get", side_effect=responses) as get_jobs_request:
            pending = monitor_ci.get_pending_job_info("token", 9004)

        self.assertEqual(pending, {"count": 1, "run_id": 9004})
        self.assertEqual(get_jobs_request.call_count, 2)
        self.assertEqual(
            [call.kwargs["params"]["page"] for call in get_jobs_request.call_args_list],
            [1, 2],
        )
        for response in responses:
            response.raise_for_status.assert_called_once_with()


class InProgressRunTests(unittest.TestCase):
    def test_completed_failed_job_is_analyzed_before_parent_run_finishes(self):
        run = {
            "id": 9002,
            "html_url": "https://example.test/in-progress-run",
            "head_sha": "current-sha",
            "status": "in_progress",
            "conclusion": None,
        }
        completed_failure = {
            "id": 301,
            "name": "completed-failure",
            "status": "completed",
            "conclusion": "failure",
            "started_at": "2026-09-16T03:00:00Z",
            "steps": [{"name": "test", "conclusion": "failure"}],
        }
        running_job = {
            "id": 302,
            "name": "still-running",
            "status": "in_progress",
            "conclusion": None,
            "started_at": "2026-09-16T03:05:00Z",
            "steps": [],
        }
        successful_job = {
            "id": 303,
            "name": "completed-success",
            "status": "completed",
            "conclusion": "success",
            "started_at": "2026-09-16T03:00:00Z",
            "steps": [{"name": "test", "conclusion": "success"}],
        }
        jobs_response = _jobs_response(
            [completed_failure, running_job, successful_job],
            total_count=3,
        )
        analyze_result = {
            **_analysis(301, "fresh analysis", job_name="completed-failure"),
            "run_url": run["html_url"],
            "head_sha": run["head_sha"],
        }

        with (
            patch.object(monitor_ci, "get_workflow_runs", return_value=[run]),
            patch("utils.requests.get", return_value=jobs_response) as get_jobs_request,
            patch.object(
                monitor_ci,
                "get_pending_job_info",
                return_value={"count": 1, "run_id": run["id"]},
            ) as get_pending,
            patch.object(
                monitor_ci,
                "create_agent_worktree",
                return_value=Path("/tmp/in-progress-worktree"),
            ),
            patch.object(
                monitor_ci, "analyze_job_with_agent", return_value=analyze_result,
            ) as analyze,
            patch.object(monitor_ci, "remove_agent_worktree"),
        ):
            analyses, job_ids, pending = monitor_ci.monitor_workflow(
                "token",
                "target.yml",
                use_agent=True,
                agent_repo_path=Path("/workspace/sglang"),
            )

        jobs_response.raise_for_status.assert_called_once_with()
        self.assertEqual(
            get_jobs_request.call_args.args[0],
            "https://api.github.com/repos/sgl-project/sglang/actions/runs/9002/jobs",
        )
        self.assertEqual([item["job_id"] for item in analyses], [301])
        self.assertEqual(job_ids, [301])
        analyze.assert_called_once()
        self.assertEqual(analyze.call_args.args[0]["id"], 301)
        get_pending.assert_called_once_with("token", 9002, "sgl-project/sglang")
        self.assertEqual(pending, [{"count": 1, "run_id": 9002}])


class WorkflowConfigurationTests(unittest.TestCase):
    def test_production_matrix_defaults_match_monitor_workflows(self):
        workflow_lines = (
            (ROOT / ".github/workflows/ci-monitor.yml")
            .read_text(encoding="utf-8")
            .splitlines()
        )
        start = next(
            i for i, line in enumerate(workflow_lines)
            if line.strip() == "DEFAULT_WORKFLOWS: |"
        )
        matrix_defaults = []
        for line in workflow_lines[start + 1:]:
            if not line.startswith("    "):
                break
            matrix_defaults.append(line.strip())

        expected = [
            "release-docker-amd-rocm10.yml",
            "release-docker-amd-rocm720-nightly.yml",
            "release-docker-amd-gfx1151-nightly.yml",
            "release-docker-amd-miles-rocm10-nightly.yml",
            "release-docker-amd-miles-rocm724-nightly.yml",
            "pr-test-amd.yml",
            "nightly-test-amd.yml",
            "nightly-amd-mi355x-disagg.yml",
            "nightly-benchmark-amd.yml",
            "nightly-test-amd-miles-rocm10.yml",
            "nightly-test-amd-miles-rocm10-mi30x.yml",
            "amd-aiter-scout.yml",
            "sgl-project/sgl-amd-mono/nightly-amd.yml",
            "sgl-project/sgl-amd-mono/pr-test-amd.yml",
            "radixark/miles/pr-test-rocm.yml",
        ]
        self.assertEqual(monitor_ci.MONITORED_WORKFLOWS, expected)
        self.assertEqual(matrix_defaults, expected)


class JobReportOrderTests(unittest.TestCase):
    def test_pr_test_jobs_follow_stage_order(self):
        names = [
            "multimodal-gen-test-1-gpu-amd (rocm10, linux-mi300-1gpu-sglang, 0)",
            "stage-c-test-large-8-gpu-amd (rocm10, linux-mi300-8gpu-sglang, 2)",
            "unknown-job (rocm10)",
            "jit-kernel-unit-test-amd (rocm10, linux-mi300-1gpu-sglang)",
            "stage-b-test-1-gpu-small-amd (rocm10, linux-mi300-1gpu-sglang, 10)",
            "stage-b-test-1-gpu-small-amd (rocm10, linux-mi300-1gpu-sglang, 2)",
            "sgl-kernel-unit-test-amd (rocm10, linux-mi300-1gpu-sglang)",
            "stage-a-test-1-gpu-small-amd (rocm10, linux-mi300-1gpu-sglang)",
        ]
        jobs = [_analysis(i, "x", job_name=n) for i, n in enumerate(names)]

        ordered = monitor_ci.sort_job_analyses("pr-test-amd.yml", jobs)

        self.assertEqual([ja["job_name"] for ja in ordered], [
            "stage-a-test-1-gpu-small-amd (rocm10, linux-mi300-1gpu-sglang)",
            "stage-b-test-1-gpu-small-amd (rocm10, linux-mi300-1gpu-sglang, 2)",
            "stage-b-test-1-gpu-small-amd (rocm10, linux-mi300-1gpu-sglang, 10)",
            "stage-c-test-large-8-gpu-amd (rocm10, linux-mi300-8gpu-sglang, 2)",
            "jit-kernel-unit-test-amd (rocm10, linux-mi300-1gpu-sglang)",
            "sgl-kernel-unit-test-amd (rocm10, linux-mi300-1gpu-sglang)",
            "multimodal-gen-test-1-gpu-amd (rocm10, linux-mi300-1gpu-sglang, 0)",
            "unknown-job (rocm10)",
        ])

    def test_pr_test_jobs_group_by_rocm_with_default_first(self):
        names = [
            "stage-a-test-1-gpu-small-amd (rocm720, linux-mi300-1gpu-sglang)",
            "multimodal-gen-test-1-gpu-amd (rocm724, linux-mi300-1gpu-sglang, 0)",
            "stage-a-test-1-gpu-small-amd (rocm724, linux-mi300-1gpu-sglang)",
            "multimodal-gen-test-1-gpu-amd (rocm10, linux-mi300-1gpu-sglang, 0)",
            "stage-c-test-large-8-gpu-amd-mi35x (rocm10, linux-mi35x-gpu-8, 2)",
            "stage-b-test-1-gpu-small-amd (rocm720, linux-mi300-1gpu-sglang, 1)",
        ]
        jobs = [_analysis(i, "x", job_name=n) for i, n in enumerate(names)]

        ordered = monitor_ci.sort_job_analyses("pr-test-amd.yml", jobs)

        self.assertEqual([ja["job_name"] for ja in ordered], [
            "stage-c-test-large-8-gpu-amd-mi35x (rocm10, linux-mi35x-gpu-8, 2)",
            "multimodal-gen-test-1-gpu-amd (rocm10, linux-mi300-1gpu-sglang, 0)",
            "stage-a-test-1-gpu-small-amd (rocm724, linux-mi300-1gpu-sglang)",
            "multimodal-gen-test-1-gpu-amd (rocm724, linux-mi300-1gpu-sglang, 0)",
            "stage-a-test-1-gpu-small-amd (rocm720, linux-mi300-1gpu-sglang)",
            "stage-b-test-1-gpu-small-amd (rocm720, linux-mi300-1gpu-sglang, 1)",
        ])

    def test_other_workflows_keep_their_order(self):
        jobs = [_analysis(1, "x", job_name="b"), _analysis(2, "x", job_name="a")]
        ordered = monitor_ci.sort_job_analyses("nightly-test-amd.yml", jobs)
        self.assertEqual([ja["job_id"] for ja in ordered], [1, 2])

    def test_rendered_pr_test_report_lists_stage_a_first(self):
        jobs = [
            _analysis(1, "x", job_name="multimodal-gen-test-1-gpu-amd (rocm10)"),
            _analysis(2, "x", job_name="stage-a-test-1-gpu-small-amd (rocm10)"),
        ]
        body = monitor_ci.render_workflow_comment("pr-test-amd.yml", jobs)
        self.assertLess(
            body.index("stage-a-test-1-gpu-small-amd"),
            body.index("multimodal-gen-test-1-gpu-amd"),
        )


def _report_comment(cid: int, wf: str, part: int = 1, total: int = 1) -> dict:
    return {
        "id": cid,
        "body": f"<!-- processed_job_ids: {cid} -->\n"
                f"<!-- ci-monitor-part: {part}/{total} -->\n"
                f"## `{wf}` — part {part}\n",
    }


def _cross_run_comment(cid: int, wf: str) -> dict:
    return {
        "id": cid,
        "body": monitor_ci.CROSS_RUN_MARKER_TMPL.format(wf=wf)
        + f"\n## `{wf}` — Cross-Run Pattern Summary\n",
    }


class CommentOrderTests(unittest.TestCase):
    def test_reports_are_rewritten_into_priority_order(self):
        miles = _report_comment(10, "nightly-test-amd-miles-rocm10.yml")
        nightly = _report_comment(11, "nightly-test-amd.yml")
        human = {"id": 12, "body": "looking at R281"}
        pr1 = _report_comment(13, "pr-test-amd.yml", 1, 2)
        pr_cross = _cross_run_comment(14, "pr-test-amd.yml")
        pr2 = _report_comment(15, "pr-test-amd.yml", 2, 2)
        docker = _report_comment(16, "release-docker-amd-rocm720-nightly.yml")

        edits = monitor_ci.plan_comment_order(
            [miles, nightly, human, pr1, pr_cross, pr2, docker]
        )

        layout = {c["id"]: c["body"] for c in (miles, nightly, human, pr1, pr_cross, pr2, docker)}
        layout.update(dict(edits))
        self.assertEqual([layout[i] for i in sorted(layout)], [
            docker["body"], pr1["body"], human["body"], pr2["body"],
            pr_cross["body"], nightly["body"], miles["body"],
        ])
        self.assertNotIn(12, dict(edits))

    def test_ordered_issue_needs_no_edits(self):
        comments = [
            _report_comment(1, "pr-test-amd.yml"),
            _cross_run_comment(2, "pr-test-amd.yml"),
            _report_comment(3, "nightly-test-amd.yml"),
            {"id": 4, "body": "human reply"},
            _report_comment(5, "amd-aiter-scout.yml"),
        ]
        self.assertEqual(monitor_ci.plan_comment_order(comments), [])

    @patch.object(monitor_ci.time, "sleep")
    @patch.object(monitor_ci, "update_comment")
    @patch.object(monitor_ci, "get_issue_comments")
    def test_order_workflow_comments_applies_the_plan(self, get_comments, update, _sleep):
        get_comments.return_value = [
            _report_comment(1, "nightly-test-amd.yml"),
            _report_comment(2, "pr-test-amd.yml"),
        ]
        edited = monitor_ci.order_workflow_comments("token", "owner/bot", 7)
        self.assertEqual(edited, 2)
        self.assertEqual(
            [c.args[2] for c in update.call_args_list], [1, 2],
        )
        self.assertIn("pr-test-amd.yml", update.call_args_list[0].args[3])


class PublishAfterReorderTests(unittest.TestCase):
    @patch.object(monitor_ci, "maybe_publish_cross_run_summary")
    @patch.object(monitor_ci, "post_comment", return_value={"id": 99})
    @patch.object(monitor_ci, "update_comment")
    def test_cached_id_is_not_reused_when_comment_holds_other_report(
        self, update, post, _cross,
    ):
        today = "2026-10-21"
        state = {"daily_comments": {today: {"issue_number": 7, "workflows": {
            "pr-test-amd.yml": {"comment_id": 1, "owned": True, "overflow_ids": [],
                                "job_analyses": []},
        }}}}
        # Comment 1 was rewritten by order_workflow_comments to another report.
        comments = [_report_comment(1, "release-docker-amd-rocm720-nightly.yml")]

        monitor_ci.publish_workflow_report(
            "token", "owner/bot", "pr-test-amd.yml",
            [_analysis(5, "fresh", job_name="stage-a-test")], [], state,
            gh_comments=comments, use_agent=False, date_str=today,
        )

        update.assert_not_called()
        post.assert_called_once()
        wf_state = state["daily_comments"][today]["workflows"]["pr-test-amd.yml"]
        self.assertEqual(wf_state["comment_id"], 99)
        self.assertNotIn("unpublished", wf_state)

    @patch.object(monitor_ci, "post_comment")
    @patch.object(monitor_ci, "get_issue_comments", side_effect=monitor_ci.requests.HTTPError("502"))
    def test_failed_comment_fetch_keeps_analyses_for_next_run(self, _get, post):
        today = "2026-10-21"
        state = {"daily_comments": {today: {"issue_number": 7, "workflows": {}}}}

        with self.assertRaises(monitor_ci.requests.HTTPError):
            monitor_ci.publish_workflow_report(
                "token", "owner/bot", "pr-test-amd.yml",
                [_analysis(5, "fresh")], [], state,
                gh_comments=None, use_agent=False, date_str=today,
            )

        post.assert_not_called()
        wf_state = state["daily_comments"][today]["workflows"]["pr-test-amd.yml"]
        self.assertTrue(wf_state["unpublished"])
        self.assertEqual([ja["job_id"] for ja in wf_state["job_analyses"]], [5])


class CrossJobFailureTests(unittest.TestCase):
    WF = "pr-test-amd.yml"
    TODAY = "2026-10-26"

    def _published(self, cross: str, *analyses: dict) -> dict:
        body = monitor_ci.render_workflow_comment_parts(self.WF, list(analyses), [], cross)[0]
        return {"id": 1, "body": body}

    def _publish(self, comments: list[dict], new: list[dict]) -> str:
        state = {"daily_comments": {self.TODAY: {"issue_number": 7, "workflows": {}}}}
        with patch.object(monitor_ci, "update_comment") as update, \
                patch.object(monitor_ci, "post_comment", return_value={"id": 99}), \
                patch.object(monitor_ci, "maybe_publish_cross_run_summary"):
            monitor_ci.publish_workflow_report(
                "token", "owner/bot", self.WF, new, [], state,
                gh_comments=comments, use_agent=True, date_str=self.TODAY,
            )
        wf_state = state["daily_comments"][self.TODAY]["workflows"][self.WF]
        self.assertNotIn("unpublished", wf_state)
        return update.call_args_list[0].args[3]

    @patch.object(monitor_ci, "cross_job_analysis", side_effect=RuntimeError("Claude Code timed out after 1200s"))
    def test_failed_summary_publishes_jobs_under_the_previous_summary(self, _cross):
        old = self._published("**Counts**: 2 failures · 1 clusters\n\nOLD TABLE", _analysis(1, "a"), _analysis(2, "b"))

        body = self._publish([old], [_analysis(3, "fresh")])

        self.assertIn("OLD TABLE", body)
        self.assertIn(monitor_ci.CROSS_STALE_MARKER, body)
        self.assertIn("timed out after 1200s", body)
        self.assertIn('data-job-id="3"', body)
        self.assertTrue(monitor_ci.cross_summary_is_stale([{"id": 1, "body": body}], self.WF))

        # A second failure keeps one note, not two.
        again = self._publish([{"id": 1, "body": body}], [])
        self.assertEqual(again.count(monitor_ci.CROSS_STALE_MARKER), 1)
        self.assertIn("OLD TABLE", again)

    def test_refreshed_summary_drops_the_stale_note(self):
        with patch.object(monitor_ci, "cross_job_analysis", side_effect=RuntimeError("timeout")):
            stale = self._publish(
                [self._published("**Counts**: old", _analysis(1, "a"), _analysis(2, "b"))], [],
            )
        with patch.object(monitor_ci, "cross_job_analysis", return_value="**Counts**: 2 failures · NEW"):
            body = self._publish([{"id": 1, "body": stale}], [])

        self.assertNotIn(monitor_ci.CROSS_STALE_MARKER, body)
        self.assertIn("NEW", body)
        self.assertFalse(monitor_ci.cross_summary_is_stale([{"id": 1, "body": body}], self.WF))

    def test_published_cross_summary_without_a_summary(self):
        self.assertEqual(monitor_ci.published_cross_summary(None), "")
        no_summary = self._published("", _analysis(1, "a"))
        self.assertEqual(monitor_ci.published_cross_summary(no_summary), "")


class RunOneshotFailureTests(unittest.TestCase):
    @patch.dict(os.environ, {"BUILD_DAILY_SUMMARY": "false"}, clear=False)
    @patch.object(monitor_ci, "save_state")
    @patch.object(monitor_ci, "publish_workflow_report", side_effect=RuntimeError("boom"))
    @patch.object(monitor_ci, "monitor_workflow", return_value=([_analysis(1, "a")], [1], []))
    @patch.object(monitor_ci, "get_issue_comments", return_value=[])
    @patch.object(monitor_ci, "find_daily_issue", return_value=77)
    @patch.object(monitor_ci, "load_state", return_value={})
    def test_errored_workflow_is_returned(self, *_mocks):
        failed = monitor_ci.run_oneshot(
            "token", "owner/bot", "daily-issue", ["a.yml"], 24, "main", use_agent=False,
        )
        self.assertEqual(failed, ["a.yml"])

    @patch.dict(os.environ, {"BUILD_DAILY_SUMMARY": "false"}, clear=False)
    @patch.object(monitor_ci, "save_state")
    @patch.object(monitor_ci, "publish_workflow_report")
    @patch.object(monitor_ci, "monitor_workflow", return_value=([], [], []))
    @patch.object(monitor_ci, "find_daily_issue", return_value=77)
    @patch.object(monitor_ci, "load_state", return_value={})
    def test_stale_summary_is_retried_without_new_failures(self, _load, _find, _monitor, publish, _save):
        stale = {"id": 5, "body": "<!-- ci-monitor-part: 1/1 -->\n## `a.yml` — 2 failure(s)\n"
                                  + monitor_ci.CROSS_STALE_MARKER}
        with patch.object(monitor_ci, "get_issue_comments", return_value=[stale]):
            failed = monitor_ci.run_oneshot(
                "token", "owner/bot", "daily-issue", ["a.yml"], 24, "main", use_agent=False,
            )
        self.assertEqual(failed, [])
        publish.assert_called_once()


    @patch.dict(os.environ, {"BUILD_DAILY_SUMMARY": "false", "AUTO_RERUN": "on"}, clear=False)
    @patch.object(monitor_ci, "save_state")
    @patch.object(monitor_ci, "publish_workflow_report")
    @patch.object(monitor_ci, "get_issue_comments", return_value=[])
    @patch.object(monitor_ci, "find_daily_issue", return_value=77)
    @patch.object(monitor_ci, "load_state", return_value={})
    def test_new_auto_rerun_is_published_without_new_failures(
        self, _load, _find, _comments, publish, _save,
    ):
        def monitor(*_args, auto_rerun_records=None, **_kwargs):
            auto_rerun_records["1:1"] = {"workflow": "a.yml", "decision": "rerun-failed-jobs"}
            return [], [], []

        with patch.object(monitor_ci, "monitor_workflow", side_effect=monitor):
            monitor_ci.run_oneshot(
                "token", "owner/bot", "daily-issue", ["a.yml"], 24, "main", use_agent=False,
            )
        publish.assert_called_once()

    @patch.dict(os.environ, {"BUILD_DAILY_SUMMARY": "true", "AUTO_RERUN": "on", "AUTO_RERUN_TOKEN": "t"}, clear=False)
    @patch("ledger_reports.load", return_value=Mock(for_workflow=Mock(return_value=([], ""))))
    @patch.object(monitor_ci, "claude_code_available")
    @patch.object(monitor_ci, "save_state")
    @patch.object(monitor_ci, "publish_workflow_report")
    @patch.object(monitor_ci, "get_issue_comments")
    @patch.object(monitor_ci, "find_daily_issue", return_value=77)
    @patch.object(monitor_ci, "load_state", return_value={})
    def test_without_analyses_no_agent_runs(self, _load, _find, comments, publish, save, agent, reports):
        result = "rerun"

        def monitor(*_args, auto_rerun_records=None, **kwargs):
            self.assertFalse(kwargs["analyze"])
            auto_rerun_records[f"{len(auto_rerun_records) + 1}:1"] = {
                "workflow": "a.yml", "decision": "rerun-failed-jobs", "result": result, "reason": "HTTP 401",
                "run_url": "https://github.com/o/r/actions/runs/1", "jobs": [{"name": "stage-a", "id": 9, "cause": "lost"}]}
            return [], [], []

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": f"{tmp}/s.md"}), \
                patch.object(monitor_ci, "monitor_workflow", side_effect=monitor), \
                patch("daily_cross_workflow_summary.build_and_publish_summary") as summary:
            failed = monitor_ci.run_oneshot(
                "token", "owner/bot", "daily-issue", ["a.yml"], 24, "main", use_agent=True, analyze=False,
            )
            shown = Path(f"{tmp}/s.md").read_text(encoding="utf-8")
            result = "error"  # GitHub refused the re-run: the job fails
            refused = monitor_ci.run_oneshot("token", "owner/bot", "daily-issue", ["a.yml"], 24, "main", analyze=False)

            def unreadable(*args, **kwargs):  # a later run of it could not be read: the re-run made still shows
                monitor(*args, **kwargs)
                raise RuntimeError("503")

            with patch.object(monitor_ci, "monitor_workflow", side_effect=unreadable):
                broken = monitor_ci.run_oneshot("token", "owner/bot", "daily-issue", ["a.yml"], 24, "main", analyze=False)
            self.assertEqual(Path(f"{tmp}/s.md").read_text(encoding="utf-8").count("## `a.yml`"), 3)
        self.assertEqual((failed, refused, broken), ([], ["a.yml"], ["a.yml"]))
        self.assertIn("## `a.yml`", shown)  # the job's summary page shows its re-runs
        self.assertIn("🔁 re-run", shown)
        agent.assert_not_called()  # no agent needed
        comments.assert_not_called()
        publish.assert_not_called()  # the ledger has not read its jobs yet: no report from it
        reports.return_value.for_workflow.assert_called_with("a.yml")
        summary.assert_not_called()
        self.assertTrue(save.called)  # the re-run decisions are kept

    @patch.dict(os.environ, {"BUILD_DAILY_SUMMARY": "false", "AUTO_RERUN": "off"}, clear=False)
    @patch.object(monitor_ci, "claude_code_available")
    @patch.object(monitor_ci, "save_state")
    @patch.object(monitor_ci, "publish_workflow_report")
    @patch.object(monitor_ci, "monitor_workflow", return_value=([], [], []))
    @patch.object(monitor_ci, "find_daily_issue", return_value=77)
    @patch.object(monitor_ci, "load_state", return_value={})
    def test_without_analyses_each_report_comes_from_the_ledger(self, _load, _find, monitor, publish, _save, agent):
        blocks = [_analysis(5, "from the ledger")]
        with patch("ledger_reports.load", return_value=Mock(for_workflow=Mock(return_value=(blocks, "**Counts**: 1")))):
            failed = monitor_ci.run_oneshot("token", "owner/bot", "daily-issue", ["a.yml"], 24, "main", analyze=False)
        self.assertEqual(failed, [])
        self.assertFalse(monitor.call_args.kwargs["analyze"])
        publish.assert_called_once()
        self.assertEqual(publish.call_args.args[:5], ("token", "owner/bot", "a.yml", blocks, []))
        self.assertEqual(publish.call_args.kwargs["ledger_summary"], "**Counts**: 1")
        self.assertFalse(publish.call_args.kwargs["use_agent"])
        agent.assert_not_called()

    @patch.dict(os.environ, {"BUILD_DAILY_SUMMARY": "false", "AUTO_RERUN": "off"}, clear=False)
    @patch.object(monitor_ci, "save_state")
    @patch.object(monitor_ci, "publish_workflow_report")
    @patch.object(monitor_ci, "monitor_workflow", return_value=([], [], []))
    @patch.object(monitor_ci, "find_daily_issue", return_value=None)
    @patch.object(monitor_ci, "load_state", return_value={})
    def test_without_analyses_a_report_goes_only_into_an_issue_that_exists(self, _load, _find, _monitor, publish, _save):
        # A job that started past midnight finds no issue for its day: it opens none, as its parallel jobs would too.
        blocks = [_analysis(5, "from the ledger")]
        with patch("ledger_reports.load", return_value=Mock(for_workflow=Mock(return_value=(blocks, "**Counts**: 1")))):
            failed = monitor_ci.run_oneshot("token", "owner/bot", "daily-issue", ["a.yml"], 24, "main", analyze=False)
        self.assertEqual(failed, [])
        publish.assert_not_called()

    @patch.dict(os.environ, {"BUILD_DAILY_SUMMARY": "true", "AUTO_RERUN": "off"}, clear=False)
    @patch.object(monitor_ci, "claude_code_available", return_value=False)
    @patch.object(monitor_ci, "save_state")
    @patch.object(monitor_ci, "publish_workflow_report")
    @patch.object(monitor_ci, "monitor_workflow", return_value=([], [], [{"count": 2, "run_id": 9}]))
    @patch.object(monitor_ci, "find_daily_issue", return_value=77)
    @patch.object(monitor_ci, "load_state", return_value={})
    def test_without_analyses_an_agent_down_fails_only_the_scout(self, _load, _find, monitor, publish, _save, _agent):
        blocks = [_analysis(5, "from the ledger")]
        with patch("ledger_reports.load", return_value=Mock(for_workflow=Mock(return_value=(blocks, "**Counts**: 1")))), \
                patch("daily_cross_workflow_summary.mark_summary_stale") as stale, \
                patch("daily_cross_workflow_summary.build_and_publish_summary") as summary:
            failed = monitor_ci.run_oneshot("token", "owner/bot", "daily-issue", ["a.yml", "amd-aiter-scout.yml"], 24,
                                            "main", use_agent=True, analyze=False)
        self.assertEqual(failed, ["amd-aiter-scout.yml"])
        self.assertEqual([c.args[1] for c in monitor.call_args_list], ["a.yml"])
        stale.assert_not_called()  # the summary is the ledger's
        summary.assert_not_called()  # none without the analyses, whatever BUILD_DAILY_SUMMARY says
        self.assertEqual(publish.call_args.args[4], [{"count": 2, "run_id": 9}])  # the jobs still running

    @patch.dict(os.environ, {"BUILD_DAILY_SUMMARY": "false", "AUTO_RERUN": "off"}, clear=False)
    @patch.object(monitor_ci, "save_state")
    @patch.object(monitor_ci, "publish_workflow_report")
    @patch.object(monitor_ci, "monitor_workflow", return_value=([], [], []))
    @patch.object(monitor_ci, "get_issue_comments", return_value=[])
    @patch.object(monitor_ci, "find_daily_issue", return_value=77)
    @patch.object(monitor_ci, "load_state", return_value={})
    def test_the_aiter_scout_keeps_its_per_job_analyses(self, _load, _find, _comments, monitor, _publish, _save):
        with patch("ledger_reports.load") as reports:
            monitor_ci.run_oneshot("token", "owner/bot", "daily-issue", ["amd-aiter-scout.yml"], 24, "main",
                                   use_agent=False, analyze=False)
        self.assertTrue(monitor.call_args.kwargs["analyze"])  # its origins need the agents
        reports.assert_not_called()

    @patch.dict(os.environ, {"BUILD_DAILY_SUMMARY": "false", "AUTO_RERUN": "off"}, clear=False)
    @patch.object(monitor_ci, "save_state")
    @patch.object(monitor_ci, "publish_workflow_report")
    @patch.object(monitor_ci, "monitor_workflow", return_value=([], [], []))
    @patch.object(monitor_ci, "find_daily_issue", return_value=77)
    @patch.object(monitor_ci, "load_state", return_value={})
    def test_a_ledger_it_cannot_read_fails_the_job_and_reruns_go_on(self, _load, _find, monitor, publish, _save):
        with patch("ledger_reports.load", side_effect=RuntimeError("502")):
            failed = monitor_ci.run_oneshot("token", "owner/bot", "daily-issue", ["a.yml"], 24, "main", analyze=False)
        self.assertEqual(failed, ["reports from the CI ledger"])
        monitor.assert_called_once()  # the re-runs still go
        publish.assert_not_called()

    @patch.dict(os.environ, {"AUTO_RERUN": "on", "AUTO_RERUN_TOKEN": "t"}, clear=False)
    @patch.object(monitor_ci, "save_state")
    @patch.object(monitor_ci, "monitor_workflow", return_value=([], [], []))
    @patch.object(monitor_ci, "load_state", return_value={})
    def test_stdout_mode_never_reruns(self, _load, monitor, _save):
        monitor_ci.run_oneshot(
            "token", None, "stdout", ["a.yml"], 24, "main", use_agent=False,
        )
        self.assertIsNone(monitor.call_args.kwargs["auto_rerun_records"])


def _ledger_block(job_id: int, text: str) -> dict:
    """A block ledger_reports rendered from the ledger."""
    ja = _analysis(job_id, text)
    ja["analysis"] += "\n" + monitor_ci.LEDGER_MARKER
    return ja


class LedgerReportPublishTests(unittest.TestCase):
    WF = "pr-test-amd.yml"
    TODAY = "2026-12-21"

    def _publish(self, comments, blocks, summary="**Counts**: 3 failures"):
        state = {"daily_comments": {self.TODAY: {"issue_number": 7, "workflows": {}}}}
        with patch.object(monitor_ci, "update_comment") as update, \
                patch.object(monitor_ci, "post_comment", return_value={"id": 99}) as post, \
                patch.object(monitor_ci, "cross_job_analysis") as cross, \
                patch.object(monitor_ci, "maybe_publish_cross_run_summary") as cross_run:
            monitor_ci.publish_workflow_report(
                "token", "owner/bot", self.WF, blocks, [], state,
                gh_comments=comments, use_agent=False, date_str=self.TODAY, ledger_summary=summary,
            )
        cross.assert_not_called()  # no agent
        return update, post, cross_run

    def test_an_agents_block_stays_and_the_ledgers_are_rendered_again(self):
        agent, old = _analysis(1, "the agent's analysis"), _ledger_block(2, "old ledger text")
        body = monitor_ci.render_workflow_comment_parts(self.WF, [agent, old], [], "**Counts**: 2 failures")[0]
        update, post, cross_run = self._publish(
            [{"id": 1, "body": body}],
            [_ledger_block(1, "ledger text of 1"), _ledger_block(2, "new ledger text"), _ledger_block(3, "a new job")])
        post.assert_not_called()
        sent = update.call_args.args[3]
        self.assertIn("the agent's analysis", sent)  # written today before the switch: kept as written
        self.assertNotIn("ledger text of 1", sent)
        self.assertIn("new ledger text", sent)
        self.assertNotIn("old ledger text", sent)
        self.assertIn("a new job", sent)
        self.assertIn("**Counts**: 3 failures", sent)
        self.assertIn(monitor_ci.LEDGER_METHOD, sent)
        self.assertEqual((cross_run.call_args.kwargs["use_agent"], cross_run.call_args.kwargs["method"]),
                         (False, monitor_ci.LEDGER_METHOD))

    def test_a_report_that_would_not_change_is_not_written(self):
        blocks = [_ledger_block(1, "ledger text")]
        update, post, _ = self._publish([], blocks)
        body = post.call_args.args[3]
        with patch.object(monitor_ci, "datetime") as clock:  # a later run, the same ledger
            clock.now.return_value = datetime(2030, 1, 1, tzinfo=timezone.utc)
            update, post, cross_run = self._publish([{"id": 99, "body": body}], blocks)
        update.assert_not_called()
        post.assert_not_called()
        cross_run.assert_not_called()

    def test_with_the_analyses_on_an_agents_analysis_takes_a_ledger_blocks_place(self):
        old = _ledger_block(2, "ledger text")
        body = monitor_ci.render_workflow_comment_parts(self.WF, [old], [], "**Counts**: 1 failure")[0]
        self.assertNotIn("processed_job_ids: 2", body)  # no agent analysed it: the agents do when they run
        state = {"daily_comments": {self.TODAY: {"issue_number": 7, "workflows": {self.WF: {"job_analyses": [old]}}}}}
        with patch.object(monitor_ci, "update_comment") as update, patch.object(monitor_ci, "post_comment"), \
                patch.object(monitor_ci, "maybe_publish_cross_run_summary"):
            monitor_ci.publish_workflow_report(
                "token", "owner/bot", self.WF, [_analysis(2, "the agent's analysis")], [], state,
                gh_comments=[{"id": 1, "body": body}], use_agent=False, date_str=self.TODAY,
            )
        sent = update.call_args.args[3]
        self.assertIn("the agent's analysis", sent)
        self.assertNotIn("ledger text", sent)
        self.assertIn("processed_job_ids: 2 -->", sent)

    def test_a_ledger_block_of_an_earlier_day_is_no_analysis_to_reuse(self):
        state = {"daily_comments": {"2026-12-20": {"workflows": {self.WF: {
            "job_analyses": [_ledger_block(5, "from the ledger"), _analysis(6, "the agent's")]}}}}}
        self.assertEqual(sorted(monitor_ci.get_prior_analyses_by_job_id(state, self.WF, self.TODAY)), [6])

    def test_the_job_table_stays_in_its_size(self):
        many = [_ledger_block(i, "x") for i in range(1, 400)]
        part = monitor_ci.render_workflow_comment_parts(self.WF, many, [], "**Counts**: 399 failures")[0]
        table = part.split("| Job | Failed Steps | Started |")[1].split("### Per-Job Analysis")[0]
        self.assertLessEqual(len(table), monitor_ci.JOB_TABLE_MAX_CHARS + 200)
        self.assertIn("more jobs: each has its block below", table)


class MainTests(unittest.TestCase):
    def test_no_analysis_needs_no_llm_and_runs_without_analyses(self):
        argv = ["monitor_ci.py", "--output", "daily-issue", "--bot-repo", "o/b", "--github-token", "t",
                "--no-use-agent", "--no-analysis", "--workflows", "a.yml"]
        env = {k: v for k, v in os.environ.items() if not k.startswith("LLM_GATEWAY")}
        with patch.object(sys, "argv", argv), patch.dict(os.environ, env, clear=True), \
             patch.object(monitor_ci, "run_oneshot", return_value=[]) as run:
            monitor_ci.main()
        self.assertFalse(run.call_args.kwargs["analyze"])
        stdout = [a if a != "daily-issue" else "stdout" for a in argv]  # re-runs only from the daily-issue path
        with patch.object(sys, "argv", stdout), patch.object(monitor_ci, "run_oneshot") as run, self.assertRaises(SystemExit):
            monitor_ci.main()
        run.assert_not_called()


class IssueCommentPaginationTests(unittest.TestCase):
    @patch.object(monitor_ci.requests, "get")
    def test_reads_every_page(self, get):
        pages = [
            [{"id": i} for i in range(100)],
            [{"id": i} for i in range(100, 130)],
        ]
        responses = []
        for page in pages:
            resp = Mock()
            resp.json.return_value = page
            responses.append(resp)
        get.side_effect = responses

        comments = monitor_ci.get_issue_comments("token", "owner/bot", 7)

        self.assertEqual(len(comments), 130)
        self.assertEqual(get.call_args_list[1].kwargs["params"]["page"], 2)


class RunOneshotReuseTests(unittest.TestCase):
    @patch.dict(os.environ, {"BUILD_DAILY_SUMMARY": "true"}, clear=False)
    @patch("daily_cross_workflow_summary.build_and_publish_summary")
    @patch.object(monitor_ci, "save_state")
    @patch.object(monitor_ci, "publish_workflow_report")
    @patch.object(monitor_ci, "get_issue_comments", return_value=[])
    @patch.object(monitor_ci, "find_daily_issue", return_value=77)
    @patch.object(monitor_ci, "remove_agent_worktree")
    @patch.object(monitor_ci, "create_agent_worktree")
    @patch.object(monitor_ci, "analyze_job_with_agent")
    @patch.object(monitor_ci, "get_failed_jobs")
    @patch.object(monitor_ci, "get_workflow_runs")
    @patch.object(monitor_ci, "ensure_sglang_repo", return_value=Path("/workspace/sglang"))
    @patch.object(monitor_ci, "claude_code_available", return_value=True)
    @patch.object(monitor_ci, "load_state")
    def test_reused_analysis_is_published_into_new_daily_issue(
        self,
        load_state,
        _claude_available,
        _ensure_repo,
        get_runs,
        get_jobs,
        analyze,
        create_worktree,
        remove_worktree,
        _find_issue,
        _get_comments,
        publish,
        _save_state,
        build_summary,
    ):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        yesterday = (
            datetime.now(timezone.utc) - timedelta(days=1)
        ).strftime("%Y-%m-%d")
        cached = _analysis(101, "cached analysis")
        load_state.return_value = {
            "daily_comments": {
                yesterday: {
                    "issue_number": 76,
                    "workflows": {
                        "target.yml": {"job_analyses": [cached]},
                    },
                },
            },
        }
        get_runs.return_value = [{
            "id": 9001,
            "html_url": "https://example.test/current-run",
            "head_sha": "current-sha",
            "status": "completed",
            "conclusion": "failure",
        }]
        get_jobs.return_value = [{
            "id": 101,
            "name": "test-job",
            "started_at": f"{today}T01:00:00Z",
            "steps": [{"name": "test", "conclusion": "failure"}],
        }]

        monitor_ci.run_oneshot(
            "token",
            "owner/bot",
            "daily-issue",
            ["target.yml"],
            24,
            "main",
            use_agent=True,
        )

        analyze.assert_not_called()
        create_worktree.assert_not_called()
        remove_worktree.assert_not_called()
        publish.assert_called_once()
        published_analyses = publish.call_args.args[3]
        self.assertEqual(len(published_analyses), 1)
        self.assertEqual(published_analyses[0]["job_id"], 101)
        self.assertEqual(published_analyses[0]["analysis"], cached["analysis"])
        self.assertEqual(publish.call_args.kwargs["date_str"], today)
        build_summary.assert_called_once_with(
            "token", "owner/bot", use_agent=True, date_str=today,
        )


if __name__ == "__main__":
    unittest.main()


NOW = datetime(2026, 10, 31, 12, 0, tzinfo=timezone.utc)


def _iso(hours_ago: float) -> str:
    return (NOW - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run(run_id: int, status: str, conclusion: str | None, created_h: float, updated_h: float) -> dict:
    return {"id": run_id, "status": status, "conclusion": conclusion,
            "created_at": _iso(created_h), "updated_at": _iso(updated_h)}


class WorkflowRunSelectionTests(unittest.TestCase):
    """Runs often last 20-40 h; failed jobs late in a run must still be analysed."""

    def select(self, by_status: dict[str, list[dict]], **kwargs) -> tuple[list[dict], list[dict]]:
        calls = []

        def fake_get(url, headers=None, params=None, **_):
            calls.append(params)
            resp = Mock(status_code=200)
            resp.json.return_value = {"workflow_runs": by_status.get(params["status"], [])}
            return resp

        class FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return NOW

        with patch.object(monitor_ci.requests, "get", side_effect=fake_get), \
                patch.object(monitor_ci, "datetime", FrozenDatetime):
            runs = monitor_ci.get_workflow_runs("token", "pr-test-amd.yml", **kwargs)
        return runs, calls

    def test_unfinished_run_older_than_the_window_is_kept(self):
        # pr-test-amd 40503413710: created 10-27 12:23, its last jobs ran 10-29 05:22.
        runs, calls = self.select({"in_progress": [_run(1, "in_progress", None, 30, 0.5)]})
        self.assertEqual([r["id"] for r in runs], [1])
        self.assertEqual(calls[0]["created"], ">=" + _iso(monitor_ci.MAX_RUN_AGE_HOURS))

    def test_pending_runs_are_queried(self):
        runs, calls = self.select({"pending": [_run(2, "pending", None, 5, 5)]})
        self.assertIn("pending", [c["status"] for c in calls])
        self.assertEqual([r["id"] for r in runs], [2])

    def test_completed_runs_are_chosen_by_when_they_finished(self):
        completed = [
            _run(10, "completed", "failure", 50, 2),     # long run, finished today: kept
            _run(11, "completed", "failure", 30, 26),    # finished before the window: dropped
            _run(12, "completed", "success", 3, 1),      # green: dropped
            _run(13, "completed", "cancelled", 6, 4),
        ]
        runs, _ = self.select({"completed": completed})
        self.assertEqual([r["id"] for r in runs], [10, 13])

    def test_cap_applies_to_completed_runs_only(self):
        completed = [_run(20 + i, "completed", "failure", 10 + i, i) for i in range(7)]
        unfinished = [_run(1, "in_progress", None, 40, 1), _run(2, "queued", None, 2, 2)]
        runs, _ = self.select(
            {"completed": completed, "in_progress": unfinished[:1], "queued": unfinished[1:]},
            max_runs=5,
        )
        self.assertEqual([r["id"] for r in runs], [1, 2, 20, 21, 22, 23, 24])


class GitHubRetryTests(unittest.TestCase):
    def setUp(self):
        import utils
        p = patch.object(utils.time, "sleep")
        self.sleep = p.start()
        self.addCleanup(p.stop)

    def responses(self, *codes):
        out = []
        for code in codes:
            resp = Mock(status_code=code)
            resp.json.return_value = {"jobs": []}
            out.append(resp)
        return out

    def test_502_is_retried_until_success(self):
        import utils
        with patch.object(utils.requests, "get", side_effect=self.responses(502, 503, 200)) as get:
            resp = utils.gh_get("https://api.github.com/x", headers={})
        self.assertEqual((resp.status_code, get.call_count), (200, 3))
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], list(utils.GH_RETRY_DELAYS[:2]))

    def test_gives_up_and_returns_the_last_error(self):
        import utils
        codes = [502] * (len(utils.GH_RETRY_DELAYS) + 1)
        with patch.object(utils.requests, "get", side_effect=self.responses(*codes)) as get:
            resp = utils.gh_get("https://api.github.com/x", headers={})
        self.assertEqual((resp.status_code, get.call_count), (502, len(codes)))

    def test_client_errors_are_not_retried(self):
        import utils
        with patch.object(utils.requests, "get", side_effect=self.responses(404)) as get:
            self.assertEqual(utils.gh_get("https://api.github.com/x", headers={}).status_code, 404)
        self.assertEqual(get.call_count, 1)

    def test_connection_errors_are_retried_then_raised(self):
        import utils
        err = utils.requests.ConnectionError("reset")
        with patch.object(utils.requests, "get", side_effect=[err, self.responses(200)[0]]):
            self.assertEqual(utils.gh_get("https://api.github.com/x", headers={}).status_code, 200)
        with patch.object(utils.requests, "get", side_effect=err):
            with self.assertRaises(utils.requests.ConnectionError):
                utils.gh_get("https://api.github.com/x", headers={})

    def test_a_body_cut_off_mid_transfer_is_retried(self):
        # 2026-11-12: "Connection broken: BrokenPipeError" while reading a job log.
        import utils
        err = utils.requests.exceptions.ChunkedEncodingError("broken")
        with patch.object(utils.requests, "get", side_effect=[err, self.responses(200)[0]]):
            self.assertEqual(utils.gh_get("https://api.github.com/x", headers={}).status_code, 200)

    def test_reads_time_out_by_default(self):
        # 2026-11-12: a read with no timeout hung a CI-status check for 2.5 hours.
        import utils
        with patch.object(utils.requests, "get", side_effect=self.responses(200, 200)) as get:
            utils.gh_get("https://api.github.com/x", headers={})
            utils.gh_get("https://api.github.com/x", headers={}, timeout=30)
        self.assertEqual([c.kwargs["timeout"] for c in get.call_args_list], [utils.GH_TIMEOUT, 30])

    def test_no_script_calls_github_without_a_timeout(self):
        # check_ci_for_pr, review_pr and analyze_url called requests.get directly,
        # and post_comment and other writes had no timeout either, so a stalled
        # connection there still hung forever after gh_get got one.
        import ast
        methods = {"get", "post", "patch", "put", "delete", "request"}
        missing = []
        for path in sorted((ROOT / "scripts").glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr in methods and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == "requests"
                        and not any(k.arg in ("timeout", None) for k in node.keywords)):
                    missing.append(f"{path.name}:{node.lineno}")
        self.assertEqual(missing, [], "use gh_get() or pass timeout=")

    def test_pr_head_lookup_goes_through_gh_get(self):
        import check_ci_for_pr
        import utils
        resp = self.responses(200)[0]
        resp.json.return_value = {"head": {"sha": "abc"}}
        with patch.object(utils.requests, "get", return_value=resp) as get:
            self.assertEqual(check_ci_for_pr.get_pr_head_sha("t", 1), "abc")
        self.assertEqual(get.call_args.kwargs["timeout"], utils.GH_TIMEOUT)

    def test_a_502_no_longer_fails_the_monitor(self):
        # 2026-10-29 18:02: one 502 on the jobs list failed the pr-test-amd monitor job.
        import utils
        jobs = Mock(status_code=200)
        jobs.json.return_value = {"jobs": [{"id": 7, "status": "completed", "conclusion": "failure"}]}
        with patch.object(utils.requests, "get", side_effect=[*self.responses(502), jobs]):
            self.assertEqual([j["id"] for j in monitor_ci.get_failed_jobs("token", 1)], [7])


class StateRetentionTests(unittest.TestCase):
    def test_state_keeps_enough_days_for_the_oldest_run_in_view(self):
        self.assertGreaterEqual(monitor_ci.STATE_DAYS_KEPT * 24, monitor_ci.MAX_RUN_AGE_HOURS)
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(monitor_ci, "STATE_FILE", Path(tmp) / "s.json"):
            state = {"daily_comments": {f"2026-10-{d:02d}": {} for d in range(20, 31)}}
            monitor_ci.save_state(state)
        self.assertEqual(sorted(state["daily_comments"]), [f"2026-10-{d}" for d in (27, 28, 29, 30)])


MONO = "sgl-project/sgl-amd-mono/nightly-amd.yml"


class OtherRepoWorkflowTests(unittest.TestCase):
    """A workflow of another repo is named ``owner/repo/<file>`` and read there."""

    def test_workflow_repo(self):
        import utils
        self.assertEqual(utils.workflow_repo("pr-test-amd.yml"), ("sgl-project/sglang", "pr-test-amd.yml"))
        self.assertEqual(utils.workflow_repo(MONO), ("sgl-project/sgl-amd-mono", "nightly-amd.yml"))
        self.assertEqual(
            utils.job_repo({"url": "https://api.github.com/repos/sgl-project/sgl-amd-mono/actions/jobs/1"}),
            "sgl-project/sgl-amd-mono",
        )
        self.assertEqual(utils.job_repo({}), "sgl-project/sglang")

    def test_monitored_names_are_unique_files_or_repo_paths(self):
        import utils
        names = [utils.workflow_repo(wf) for wf in monitor_ci.MONITORED_WORKFLOWS]
        self.assertEqual(len(set(names)), len(names))
        for repo, file in names:
            self.assertRegex(repo, r"^[\w.-]+/[\w.-]+$")
            self.assertRegex(file, r"^[\w.-]+\.ya?ml$")

    def test_runs_and_jobs_are_read_from_the_workflow_repo(self):
        now = datetime.now(timezone.utc)
        run = {"id": 42852364616, "status": "completed", "conclusion": "failure",
               "html_url": "https://github.com/sgl-project/sgl-amd-mono/actions/runs/42852364616",
               "head_sha": "b9f40eb", "updated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
        job = {"id": 130044473817, "name": "report", "status": "completed", "conclusion": "failure",
               "completed_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
               "steps": [{"name": "Report", "conclusion": "failure"}]}

        def fake_get(url, **kwargs):
            if url.endswith("/runs"):
                return Mock(status_code=200, json=Mock(return_value={
                    "workflow_runs": [run] if kwargs["params"]["status"] == "completed" else []}))
            return _jobs_response([job], total_count=1)

        source = Path("/workspace/sgl-project__sgl-amd-mono")
        with (
            patch("utils.requests.get", side_effect=fake_get) as get,
            patch.object(monitor_ci, "create_agent_worktree", return_value=Path("/tmp/wt")) as create,
            patch.object(monitor_ci, "analyze_job_with_agent",
                         side_effect=lambda j, *a, **k: _analysis(j["id"], "analysis")) as analyze,
            patch.object(monitor_ci, "remove_agent_worktree") as remove,
        ):
            _, job_ids, _ = monitor_ci.monitor_workflow(
                "token", MONO, use_agent=True, agent_repo_path=source, event="schedule",
            )

        self.assertEqual(job_ids, [130044473817])
        urls = [c.args[0] for c in get.call_args_list]
        self.assertTrue(all(u.startswith("https://api.github.com/repos/sgl-project/sgl-amd-mono/") for u in urls))
        self.assertIn(
            "https://api.github.com/repos/sgl-project/sgl-amd-mono/actions/workflows/nightly-amd.yml/runs", urls,
        )
        create.assert_called_once_with(130044473817, head_sha="b9f40eb", source=source)
        remove.assert_called_once_with(Path("/tmp/wt"), source)
        self.assertEqual(analyze.call_args.args[3], MONO)

    def test_report_links_commits_and_runs_in_the_workflow_repo(self):
        ja = {**_analysis(1, "analysis"), "head_sha": "b9f40eb562f4",
              "run_url": "https://github.com/sgl-project/sgl-amd-mono/actions/runs/7"}
        body = "\n".join(monitor_ci.render_workflow_comment_parts(
            MONO, [ja], pending_info=[{"count": 1, "run_id": 7}],
        ))
        self.assertIn(f"## `{MONO}`", body)
        self.assertIn(
            "**Commits**: sgl-project/sgl-amd-mono "
            "[`b9f40eb`](https://github.com/sgl-project/sgl-amd-mono/commit/b9f40eb562f4)", body,
        )
        self.assertIn("[run](https://github.com/sgl-project/sgl-amd-mono/actions/runs/7)", body)
        self.assertNotIn("sgl-project/sglang", body)
        self.assertEqual(monitor_ci.find_workflow_comment([{"id": 1, "body": body}], MONO)["id"], 1)

    def test_agent_prompt_names_the_repo_and_gets_the_artifacts(self):
        import utils
        job = {"id": 130044473817, "name": "report", "steps": [{"name": "Report", "conclusion": "failure"}]}
        run_url = "https://github.com/sgl-project/sgl-amd-mono/actions/runs/42852364616"
        wt = Path("/tmp/wt")
        with (
            patch.object(utils, "prepare_run_artifact_context",
                         return_value=wt / ".ci-context" / "mono-ci-artifacts") as artifacts,
            patch.object(utils, "claude_code_analyze", return_value="report") as agent,
        ):
            utils.analyze_job_with_agent(job, run_url, wt, MONO, head_sha="b9f40eb",
                                         event_filter="schedule", github_token="tok")
        artifacts.assert_called_once_with("tok", 42852364616, wt, MONO)
        prompt = agent.call_args.kwargs["prompt"]
        self.assertIn("Repo: sgl-project/sgl-amd-mono\n", prompt)
        self.assertIn("Log URL: https://api.github.com/repos/sgl-project/sgl-amd-mono/actions/jobs/130044473817/logs", prompt)
        self.assertIn("Artifact name prefix: mono-ci-\n", prompt)
        self.assertIn(f"Artifact context: {Path('.ci-context/mono-ci-artifacts')}/MANIFEST.md", prompt)

    def test_sglang_prompt_has_no_repo_line(self):
        import utils
        job = {"id": 1, "name": "j", "steps": []}
        with patch.object(utils, "claude_code_analyze", return_value="report") as agent:
            utils.analyze_job_with_agent(job, "https://github.com/sgl-project/sglang/actions/runs/2",
                                         Path("/tmp/wt"), "pr-test-amd.yml")
        self.assertNotIn("Repo:", agent.call_args.kwargs["prompt"])

    def test_per_pr_workflow_reads_every_event_and_branch(self):
        pr_test = "sgl-project/sgl-amd-mono/pr-test-amd.yml"
        self.assertIsNone(monitor_ci.workflow_event_filter(pr_test))
        self.assertIsNone(monitor_ci.workflow_branch_filter(pr_test, "main"))
        self.assertNotIn(pr_test, monitor_ci.CROSS_RUN_SUMMARY_WORKFLOWS)
        self.assertEqual(monitor_ci.workflow_event_filter(MONO), "schedule")
        self.assertEqual(monitor_ci.workflow_branch_filter(MONO, "main"), "main")

        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        completed = [
            {"id": 1, "status": "completed", "conclusion": "skipped", "updated_at": now},
            {"id": 2, "status": "completed", "conclusion": "failure", "updated_at": now},
        ]
        params = []

        def fake_get(url, **kwargs):
            params.append(kwargs["params"])
            runs = completed if kwargs["params"]["status"] == "completed" else []
            return Mock(status_code=200, json=Mock(return_value={"workflow_runs": runs}))

        with patch("utils.requests.get", side_effect=fake_get):
            runs = monitor_ci.get_workflow_runs("token", pr_test, branch=None, event=None)
        self.assertEqual([r["id"] for r in runs], [2])  # a skipped run has no failed job
        self.assertTrue(all("branch" not in p and "event" not in p for p in params))

    def test_miles_pr_test_reads_the_miles_clone(self):
        import utils
        clone = Path("/workspace/miles")
        with patch.object(utils, "ensure_miles_repo", return_value=clone):
            self.assertEqual(utils.ensure_source_repo("radixark/miles"), clone)
        with patch.object(utils, "ensure_miles_repo", return_value=None), \
                self.assertRaises(RuntimeError):
            utils.ensure_source_repo("radixark/miles")
        # Not one of the sglang-side Miles workflows, whose context is the dashboard's.
        self.assertFalse(utils.is_miles_workflow("radixark/miles/pr-test-rocm.yml"))
        self.assertEqual(utils.workflow_repo("radixark/miles/pr-test-rocm.yml"),
                         ("radixark/miles", "pr-test-rocm.yml"))

    def test_run_oneshot_gives_the_agents_the_workflow_repo(self):
        mono_clone = Path("/workspace/sgl-project__sgl-amd-mono")
        with (
            patch.object(monitor_ci, "claude_code_available", return_value=True),
            patch.object(monitor_ci, "ensure_sglang_repo", return_value=Path("/workspace/sglang")),
            patch.object(monitor_ci, "ensure_source_repo", return_value=mono_clone) as ensure,
            patch.object(monitor_ci, "load_state", return_value={"daily_comments": {}}),
            patch.object(monitor_ci, "save_state"),
            patch.object(monitor_ci, "monitor_workflow", return_value=([], [], [])) as monitor,
        ):
            monitor_ci.run_oneshot("token", None, "stdout", ["pr-test-amd.yml", MONO], 24, "main")
        ensure.assert_called_once_with("sgl-project/sgl-amd-mono")
        self.assertEqual(
            [c.kwargs["agent_repo_path"] for c in monitor.call_args_list],
            [Path("/workspace/sglang"), mono_clone],
        )


class LongRunJobWindowTests(unittest.TestCase):
    def test_only_failures_from_the_window_are_analysed(self):
        # disagg 40833167728: created 10-29 07:05; job 123418882508 queued 24 h and was
        # cancelled 10-30 11:26, 28 h in. Earlier failures of the run were reported then.
        now = datetime.now(timezone.utc)
        run = {"id": 9100, "html_url": "https://example.test/long-run", "head_sha": "sha",
               "status": "queued", "conclusion": None}

        def job(job_id, hours_ago, conclusion="failure"):
            return {"id": job_id, "name": f"job-{job_id}", "status": "completed",
                    "conclusion": conclusion, "started_at": "2026-10-29T11:26:00Z",
                    "completed_at": (now - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "steps": []}

        jobs_response = _jobs_response([job(1, 30), job(2, 3, "cancelled"), job(3, 1)], total_count=3)
        with (
            patch.object(monitor_ci, "get_workflow_runs", return_value=[run]),
            patch("utils.requests.get", return_value=jobs_response),
            patch.object(monitor_ci, "get_pending_job_info", return_value={"count": 0, "run_id": 9100}),
            patch.object(monitor_ci, "create_agent_worktree", return_value=Path("/tmp/wt")),
            patch.object(monitor_ci, "analyze_job_with_agent",
                         side_effect=lambda j, *a, **k: _analysis(j["id"], "analysis")) as analyze,
            patch.object(monitor_ci, "remove_agent_worktree"),
        ):
            _, job_ids, _ = monitor_ci.monitor_workflow(
                "token", "nightly-amd-mi355x-disagg.yml", hours_back=24,
                use_agent=True, agent_repo_path=Path("/workspace/sglang"),
            )

        self.assertEqual(sorted(job_ids), [2, 3])
        self.assertEqual(sorted(c.args[0]["id"] for c in analyze.call_args_list), [2, 3])
