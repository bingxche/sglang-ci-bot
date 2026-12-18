"""The daily summary rendered from the ledger: problems as the report shows them, the agent's
notes checked against the ledger, and the markers the rest of the bot reads back."""

import json
import re
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import ledger
import ledger_render as lr
from autofix_select import own_tests, problem_sections
from daily_cross_workflow_summary import extract_summary_from_body, parse_job_cluster_comment, parse_suspect_prs_comment

NOW = datetime(2026, 12, 16, 10, 40, tzinfo=timezone.utc)
LATER = datetime(2026, 12, 16, 11, 40, tzinfo=timezone.utc)
SHA = "968a59a2f15b6620dc0bbc2a28d5afe4b65138bf"
EVIDENCE = "https://github.com/sgl-project/sglang/actions/runs/1/job/1#step:5:10"


def job(jid, failures=(), *, when="2026-12-16T03:00:00Z", run=1, name="stage-b-test-1-gpu-small-amd (rocm10, linux-mi300-1gpu-sglang, 3)",
        workflow="pr-test-amd.yml", error=None, pr=0, run_at=None):
    return {"job_id": jid, "run_id": run, "repo": "sgl-project/sglang", "workflow": workflow, "name": name,
            "completed_at": when, "started_at": when, "run_created_at": run_at or when, "conclusion": "failure",
            "url": f"https://github.com/sgl-project/sglang/actions/runs/{run}/job/{jid}", "pr": pr,
            "head_sha": SHA, "commit": SHA, "image": "rocm/sgl-dev:v1.0.0-rocm10-mi30x-20261216",
            "failures": [{"file": f, "name": n, "error": e, "context": ""} for f, n, e in failures],
            "error": error, "extraction": "complete", "missing": 0}


def ledger_state(jobs, floor=700):
    incs = ledger.build_incidents(jobs)
    state = {"incidents": incs, "problems": ledger.group_problems(incs), "next_rid": 0, "updated": "2026-12-16T10:00:00Z"}
    ledger.assign_groups(state, floor)
    return state


JOBS = [
    job(1, [("test/registered/a/test_a.py", "TestA.test_x", "AttributeError: no 'accept_lens_pool'")], when="2026-12-16T03:00:00Z"),
    job(2, [("test/registered/b/test_b.py", "test_y", "ValueError: bad")], when="2026-12-10T03:00:00Z", run=2),
    job(3, [("test/registered/b/test_b.py", "test_y", "ValueError: bad")], when="2026-12-16T05:00:00Z", run=3),
    job(4, [("test/registered/c/test_c.py", "test_z", "KeyError: 'k'")], when="2026-12-13T03:00:00Z", run=4),
]
BY_ID = {j["job_id"]: j for j in JOBS}


def group_of(state, file_name):
    return next(p["group"] for p in state["problems"].values() if file_name in p["incidents"][0])


class TestViews(unittest.TestCase):
    def test_kinds(self):
        vs = {v["files"][0]: v for v in lr.views(ledger_state(JOBS), BY_ID, NOW)}
        self.assertEqual(vs["test/registered/a/test_a.py"]["kind"], "new")
        self.assertEqual(vs["test/registered/b/test_b.py"]["kind"], "back")
        self.assertEqual(vs["test/registered/c/test_c.py"]["kind"], "quiet")

    def test_an_id_from_the_daily_report_is_new_only_when_given_today(self):
        state = ledger_state(JOBS[:1])
        (p,) = state["problems"].values()
        p["group"], p["group_at"] = "R650", "report"
        (v,) = lr.views(state, {1: JOBS[0]}, NOW)
        self.assertEqual(v["kind"], "continuing")  # an older report ID: known before the ledger saw it
        p["group"] = "R728"
        state["day_floor"] = {"day": "2026-12-16", "floor": 728}
        (v,) = lr.views(state, {1: JOBS[0]}, NOW)
        self.assertEqual(v["kind"], "new")

    def test_back_again_is_measured_between_runs_not_job_ends(self):
        # The Dec 15 run's job queued a day: it ended 48 h after the Dec 14 one, but its run was
        # created the next night.
        jobs = [job(1, [("test/registered/k/test_k.py", "test_q", "ValueError: slow")], when="2026-12-14T08:39:00Z",
                    run=1, run_at="2026-12-14T04:12:00Z"),
                job(2, [("test/registered/k/test_k.py", "test_q", "ValueError: slow")], when="2026-12-16T08:28:00Z",
                    run=2, run_at="2026-12-15T04:11:00Z")]
        (v,) = lr.views(ledger_state(jobs), {j["job_id"]: j for j in jobs}, NOW)
        self.assertEqual(v["kind"], "continuing")

    def test_back_again_needs_a_run_in_between_that_did_not_fail_it(self):
        # The weekly Scout: failed Dec 12 and again Dec 16, no Scout run in between.
        jobs = [job(1, [("test/registered/k/test_k.py", "test_q", "ValueError: slow")], when="2026-12-12T22:00:00Z",
                    run=1, workflow="amd-aiter-scout.yml", run_at="2026-12-12T20:00:00Z"),
                job(2, [("test/registered/k/test_k.py", "test_q", "ValueError: slow")], when="2026-12-16T03:00:00Z",
                    run=2, workflow="amd-aiter-scout.yml", run_at="2026-12-16T02:00:00Z")]
        by_id = {j["job_id"]: j for j in jobs}
        runs = {1: {"workflow": "amd-aiter-scout.yml", "created_at": "2026-12-12T20:00:00Z", "status": "completed"},
                2: {"workflow": "amd-aiter-scout.yml", "created_at": "2026-12-16T02:00:00Z", "status": "completed"}}
        (v,) = lr.views(ledger_state(jobs), by_id, NOW, runs)
        self.assertEqual(v["kind"], "continuing")
        runs[4] = {"workflow": "pr-test-amd.yml", "created_at": "2026-12-14T20:00:00Z", "status": "completed"}
        (v,) = lr.views(ledger_state(jobs), by_id, NOW, runs)
        self.assertEqual(v["kind"], "continuing")  # another workflow's run says nothing of the Scout's
        runs[3] = {"workflow": "amd-aiter-scout.yml", "created_at": "2026-12-14T20:00:00Z", "status": "completed"}
        (v,) = lr.views(ledger_state(jobs), by_id, NOW, runs)
        self.assertEqual(v["kind"], "back")  # a run in between passed it
        # Its earlier failures older than the jobs read: back only when a run of its workflow passed since.
        state = ledger_state(jobs)
        for p in state["problems"].values():
            p["first_seen"] = "2026-11-25T00:00:00Z"
        (v,) = lr.views(state, {2: jobs[1]}, NOW, {k: r for k, r in runs.items() if k not in (1, 3)})
        self.assertEqual(v["kind"], "continuing")
        (v,) = lr.views(state, {2: jobs[1]}, NOW, {k: r for k, r in runs.items() if k != 1})
        self.assertEqual(v["kind"], "back")

    def test_only_a_run_like_today_s_failing_one_counts_as_passed_in_between(self):
        name = "stage-c-test-large-8-gpu-amd (rocm720, linux-mi300-gpu-8, 1)"
        jobs = [job(1, [("test/registered/k/test_k.py", "test_q", "ValueError: slow")], when="2026-12-12T22:00:00Z", run=1,
                    name=name, run_at="2026-12-12T20:00:00Z"),
                job(2, [("test/registered/k/test_k.py", "test_q", "ValueError: slow")], when="2026-12-16T03:00:00Z", run=2,
                    name=name, run_at="2026-12-16T02:00:00Z")]
        by_id = {j["job_id"]: j for j in jobs}
        base = {"workflow": "pr-test-amd.yml", "created_at": "2026-12-14T20:00:00Z", "status": "completed", "conclusion": "success"}
        for other in ({**base, "rocm": ["rocm10"]},             # the daily ROCm 10 run, not this leg
                      {**base, "status": "in_progress"},         # not finished
                      {**base, "conclusion": "cancelled"},       # cancelled
                      {**base, "pr": 266},                       # a PR's run
                      {**base, "workflow": "nightly-test-amd.yml"}):
            (v,) = lr.views(ledger_state(jobs), by_id, NOW, {1: {**base, "created_at": "2026-12-12T20:00:00Z"}, 9: other})
            self.assertEqual(v["kind"], "continuing", other)
        (v,) = lr.views(ledger_state(jobs), by_id, NOW, {9: {**base, "rocm": ["rocm720"]}})
        self.assertEqual(v["kind"], "back")  # recorded before the ledger kept the jobs that passed
        # A run that skipped the failing job (a benchmark point not run that day) did not pass it.
        (v,) = lr.views(ledger_state(jobs), by_id, NOW, {9: {**base, "rocm": ["rocm720"], "passed": ["other (rocm720)"]}})
        self.assertEqual(v["kind"], "continuing")
        (v,) = lr.views(ledger_state(jobs), by_id, NOW, {9: {**base, "rocm": ["rocm720"], "passed": [name]}})
        self.assertEqual(v["kind"], "back")
        # Its suite in another partition or on another pool passed: it ran there.
        moved = "stage-c-test-large-8-gpu-amd (rocm720, linux-mi300-gpu-8-b, 2)"
        (v,) = lr.views(ledger_state(jobs), by_id, NOW, {9: {**base, "rocm": ["rocm720"], "passed": [moved]}})
        self.assertEqual(v["kind"], "back")
        # Its job failed there on another test the ledger read: this one did not fail.
        red = {9: {**base, "rocm": ["rocm720"], "passed": [], "failed": {"3": name}}}
        other = job(3, [("test/registered/k/test_other.py", "test_o", "KeyError: 'o'")], when="2026-12-14T22:00:00Z", run=9,
                    name=name, run_at="2026-12-14T20:00:00Z")
        (v,) = lr.views(ledger_state(jobs), {**by_id, 3: other}, NOW, red)
        self.assertEqual(v["kind"], "back")
        for unknown in ({**other, "failures": []}, {**other, "missing": 2}, {**other, "conclusion": "cancelled"}):
            (v,) = lr.views(ledger_state(jobs), {**by_id, 3: unknown}, NOW, red)
            self.assertEqual(v["kind"], "continuing", unknown)  # it may have failed there unread
        (v,) = lr.views(ledger_state(jobs), by_id, NOW, red)
        self.assertEqual(v["kind"], "continuing")  # a failed job the ledger has not read
        # Not finished: the partition that runs it may still fail.
        (v,) = lr.views(ledger_state(jobs), by_id, NOW, {9: {**base, "rocm": ["rocm720"], "status": "in_progress", "passed": [moved]}})
        self.assertEqual(v["kind"], "continuing")
        # A PR test's problem: back when a run of that PR passed in between.
        pr_jobs = [{**j, "pr": 266} for j in jobs]
        (v,) = lr.views(ledger_state(pr_jobs), {j["job_id"]: j for j in pr_jobs}, NOW, {9: {**base, "pr": 266}})
        self.assertEqual(v["kind"], "back")
        # A run cancelled after the job passed: the job passed.
        (v,) = lr.views(ledger_state(jobs), by_id, NOW, {9: {**base, "rocm": ["rocm720"], "conclusion": "cancelled", "passed": [name]}})
        self.assertEqual(v["kind"], "back")
        # sgl-amd-mono's Saturday weekly job is its nightly one with more checks.
        mono = "sgl-project/sgl-amd-mono/nightly-amd.yml"
        nightly = [{**j, "workflow": mono, "repo": "sgl-project/sgl-amd-mono", "name": "nightly (common)"} for j in jobs]
        weekly = {**base, "workflow": mono, "passed": ["weekly (common)"]}
        (v,) = lr.views(ledger_state(nightly), {j["job_id"]: j for j in nightly}, NOW, {9: weekly})
        self.assertEqual(v["kind"], "back")
        weekly_jobs = [{**j, "name": "weekly (common)"} for j in nightly]
        (v,) = lr.views(ledger_state(weekly_jobs), {j["job_id"]: j for j in weekly_jobs}, NOW,
                        {9: {**weekly, "passed": ["nightly (common)"]}})
        self.assertEqual(v["kind"], "continuing")  # the nightly job does not run the weekly checks

    def test_problems_sharing_an_id_show_as_one(self):
        state = ledger_state(JOBS)
        for p in state["problems"].values():
            p["group"] = "R5"
        (v,) = lr.views(state, BY_ID, NOW)
        self.assertEqual((v["id"], len(v["files"]), len(v["today"])), ("R5", 3, 2))

    def test_the_drill_down_counts_each_jobs_own_cases(self):
        jobs = [job(1, [("test/registered/q/test_q.py", "test_f[a]", "RuntimeError: x")]),
                job(2, [("test/registered/q/test_q.py", "test_f[b]", "RuntimeError: x")])]
        state = ledger_state(jobs)
        (v,) = lr.views(state, {1: jobs[0], 2: jobs[1]}, NOW)
        drill = "\n".join(lr._drilldown([v], {}))
        self.assertEqual(drill.count("| 1 in `test_q.py` |"), 2)

    def test_parameters_of_one_test_share_a_row(self):
        failures = [("test/registered/q/test_qsa.py", f"test_fused[{i}]", "RuntimeError: PassManager::run failed") for i in range(5)]
        jobs = [job(1, failures, name="base-a (rocm720, linux-mi300-1gpu-sglang, 1)"),
                job(2, failures, name="base-a (rocm724, linux-mi300-1gpu-sglang, 1)")]
        (v,) = lr.views(ledger_state(jobs), {1: jobs[0], 2: jobs[1]}, NOW)
        (row,) = lr.rows(v)
        self.assertEqual((row["name"], len(row["cases"]), len(row["jobs"])), ("test_fused", 5, 2))
        self.assertNotIn("rocm72", lr._run_link(row["jobs"], {}))  # two ROCm versions: none named


class TestNotes(unittest.TestCase):
    def test_notes_are_checked(self):
        raw = {"day": {"status": "RED", "ask": "Merge #1 today", "since_last": ["ping @someone"],
                       "workflows": {"nope.yml": "x", "pr-test-amd.yml": "a | b"}},
               "problems": {
                   "R9": {"title": "not shown"},
                   "R1": {"title": "t", "hypothesis": {"confidence": "HIGH", "text": "h"},
                          "suspect": {"repo": "sgl-project/sglang", "pr": 133, "sha": SHA, "confidence": "HIGH", "evidence": "e"},
                          "fix": {"repo": "sgl-project/sglang", "number": "58122"}},
                   "R2": {"hypothesis": {"confidence": "SURE", "text": "h"}, "suspect": {"pr": 1}, "fix": "#77"},
                   "R3": {"suspect": {"repo": "sgl-project/sglang", "pr": 5, "sha": SHA, "confidence": "HIGH"}}},
               "regroup": [{"into": "R1", "from": ["R2"], "why": "same error"}, {"into": "R1", "from": "R3"}],
               "split": [{"from": "R1", "files": "test_a.py"}]}
        notes, dropped = lr.validate_notes(raw, {"R1", "R2", "R3"})
        self.assertNotIn("R9", notes["problems"])
        self.assertEqual(notes["day"]["ask"], [])  # a string is no list of asks
        self.assertEqual(notes["day"]["since_last"], ["ping @​someone"])
        self.assertEqual(list(notes["day"]["workflows"]), ["pr-test-amd.yml"])
        r1 = notes["problems"]["R1"]
        self.assertEqual(r1["hypothesis"]["confidence"], "MEDIUM")  # HIGH with no evidence link
        self.assertEqual(r1["suspect"]["confidence"], "MEDIUM")     # never above its hypothesis
        self.assertEqual(r1["fix"], {"repo": "sgl-project/sglang", "number": 58122})
        self.assertEqual(notes["problems"]["R2"]["hypothesis"]["confidence"], "SPECULATION")
        self.assertEqual(notes["problems"]["R2"]["fix"], {"repo": "sgl-project/sglang", "number": 77})
        self.assertNotIn("suspect", notes["problems"]["R2"])
        self.assertNotIn("suspect", notes["problems"].get("R3", {}))  # a suspect needs a hypothesis
        self.assertEqual(notes["regroup"], [{"into": "R1", "from": ["R2"], "why": "same error"}])
        self.assertEqual(notes["split"], [])
        self.assertTrue(any("not a monitored" in d for d in dropped))

    def test_a_suspect_in_a_repo_the_bot_does_not_comment_on_says_so(self):
        raw = {"problems": {"R1": {"hypothesis": {"confidence": "HIGH", "text": "h"}, "evidence": [EVIDENCE],
                                   "suspect": {"repo": "sgl-project/sgl-amd-mono", "pr": 133, "sha": SHA, "confidence": "HIGH"}}}}
        _, dropped = lr.validate_notes(raw, {"R1"})
        self.assertIn("sgl-project/sgl-amd-mono", dropped[0])

    def test_malformed_notes_raise_nothing(self):
        for raw in ({"day": {"ask": 1}}, {"regroup": [{"from": 1}]}, {"split": [{"files": 3}]}, {"problems": {"R1": "x"}}, []):
            lr.validate_notes(raw, {"R1"})

    def test_a_split_gives_the_named_files_their_own_id(self):
        state = ledger_state(JOBS)
        for p in state["problems"].values():
            p["group"] = "R5"
        nxt = state["next_rid"]
        done, skipped = lr.apply_split(state, [{"from": "R5", "files": ["test_b.py", "test_c.py"]}])
        groups = {p["incidents"][0].split("::")[1].rsplit("/", 1)[-1]: p["group"] for p in state["problems"].values()}
        self.assertEqual(groups, {"test_a.py": "R5", "test_b.py": f"R{nxt}", "test_c.py": f"R{nxt}"})
        self.assertEqual((len(done), skipped), (1, []))
        done, skipped = lr.apply_split(state, [{"from": "R5", "files": ["test_a.py"]}])
        self.assertEqual((done, len(skipped)), ([], 1))  # never all of it, and it says so

    def test_a_split_names_a_job_level_failure_by_its_job(self):
        recs = [{**job(j, [], name=n), "error": {"kind": "step-failed", "steps": ["Run tests"], "excerpt": "",
                                                  "exception": "NameError: name 'register_kernel' is not defined"}}
                for j, n in ((1, "nightly-2-gpu (rocm10)"), (2, "nightly-mi355x-2n (dsv4pro, deepseek-ai/De...)"))]
        state = ledger_state(recs)
        self.assertEqual(len({p["group"] for p in state["problems"].values()}), 1)  # one exception: one problem
        text, _ = lr.problems_context(lr.views(state, {r["job_id"]: r for r in recs}, NOW), {}, {})
        self.assertIn("none; job-level failures of: `nightly-2-gpu (rocm10)`, `nightly-mi355x-2n (dsv4pro, deepseek-ai/De...)`", text)
        # Without a note, it is titled by its exception, not by one job and another's step.
        body, _, _ = lr.render(state, {r["job_id"]: r for r in recs}, {}, {}, NOW, "2026-12-16")
        self.assertIn("`NameError: name 'register_kernel' is not defined` in 2 suites", body)
        rid = next(iter(state["problems"].values()))["group"]
        notes, _ = lr.validate_notes({"problems": {}, "split": [{"from": rid, "files": ["`nightly-mi355x-2n (dsv4pro, deepseek-ai/De...)`"]}]},
                                     {rid})
        done, skipped = lr.apply_split(state, notes["split"])
        self.assertEqual((len(done), skipped), (1, []))
        moved = [p for p in state["problems"].values() if p["group"] != rid]
        self.assertEqual([p.get("apart") for p in moved], [rid])
        # A job and what failed in it name that failure alone.
        state = ledger_state(recs)
        rid = next(iter(state["problems"].values()))["group"]
        done, _ = lr.apply_split(state, [{"from": rid, "files": ["nightly-2-gpu (rocm10): step Run tests"]}])
        self.assertEqual(len(done), 1)
        # A job's name is matched whole: "nightly/nightly-2-gpu (rocm10)" is no file named that job.
        state = ledger_state(recs)
        rid = next(iter(state["problems"].values()))["group"]
        _, skipped = lr.apply_split(state, [{"from": rid, "files": ["ci/nightly-2-gpu (rocm10)"]}])
        self.assertEqual(len(skipped), 1)
        # A title from a log's exception cannot open a link.
        view = {"incidents": [{"key": f"r::job:{n}::step x::e", "job_level": "step x", "exception_sig": "E: ` [fix](https://x.org) `", "jobs": [j]}
                              for j, n in ((1, "a"), (2, "b"))], "files": [], "jobs": [{"job_id": 2, "name": "b"}]}
        self.assertNotIn("`[", lr._title(view, {}).replace("``", ""))
        self.assertEqual(lr._title(view, {}).count("`"), 2)

    def test_regroup_chains_resolve_to_their_end(self):
        state = ledger_state(JOBS)
        ids = [group_of(state, f) for f in ("test_a.py", "test_b.py", "test_c.py")]
        lr.apply_regroup(state, [{"into": ids[2], "from": [ids[0]]}, {"into": ids[0], "from": [ids[1]]}])
        self.assertEqual({p["group"] for p in state["problems"].values()}, {ids[2]})

    def test_notes_follow_the_problems_the_agent_saw(self):
        state = ledger_state(JOBS)
        pids = {p["incidents"][0].split("::")[1].rsplit("/", 1)[-1]: pid for pid, p in state["problems"].items()}
        a = state["problems"][pids["test_a.py"]]["group"]
        raw, dropped, allowed = lr.rekey({"problems": {"R1": {"title": "t"}, "R2": {"title": "u"}},
                                          "split": [{"from": ["R1"], "files": ["x.py"]}], "regroup": [{"into": ["R1"], "from": ["R2"]}]},
                                         {"R1": [pids["test_a.py"]], "R2": [pids["test_b.py"], pids["test_c.py"]]}, state)
        self.assertEqual((list(raw["problems"]), allowed), ([a], {a}))
        self.assertEqual(len(dropped), 1)  # R2's problems are now under two IDs: ambiguous
        notes, _ = lr.validate_notes(raw, allowed)  # a list where an ID belongs crashes nothing
        self.assertEqual((notes["split"], notes["regroup"]), ([], []))

    def test_a_regroup_cycle_is_refused(self):
        state = ledger_state(JOBS)
        a, b = group_of(state, "test_a.py"), group_of(state, "test_b.py")
        done, refused = lr.apply_regroup(state, [{"into": b, "from": [a]}, {"into": a, "from": [b]}])
        self.assertEqual((done, len(refused)), ([], 1))
        self.assertEqual((group_of(state, "test_a.py"), group_of(state, "test_b.py")), (a, b))

    def test_evidence_is_a_github_page_and_nothing_after_it(self):
        raw = {"problems": {"R1": {"hypothesis": {"confidence": "HIGH", "text": "h"},
                                   "evidence": ["https://github.com/sgl-project/sglang/pull/1)@someone", EVIDENCE,
                                                "https://github.com/sgl-project/sglang/blob/abc/python/x.py#L3-L9"]}}}
        notes, _ = lr.validate_notes(raw, {"R1"})
        self.assertEqual(notes["problems"]["R1"]["evidence"], [EVIDENCE, "https://github.com/sgl-project/sglang/blob/abc/python/x.py#L3-L9"])

    def test_notes_of_the_wrong_shape_are_an_error(self):
        notes, dropped = lr.validate_notes({"problems": [], "day": "RED"}, {"R1"})
        self.assertFalse(notes["usable"])

    def test_the_last_notes_block_is_read(self):
        text = "```json daily-notes\n{\"day\": {\"new\": \"draft\"}}\n```\nx\n```json daily-notes\n{\"day\": {}} trailing\n```\n"
        self.assertEqual(lr.parse_notes(text), {"day": {}})
        self.assertIsNone(lr.parse_notes("```json daily-notes\nnot json\n```\n"))

    def test_a_note_is_replaced_whole_and_dies_with_its_id(self):
        old = {"day": {"ask": ["a"]}, "problems": {"R1": {"suspect": {"pr": 1}, "title": "t"}, "R2": {"title": "gone"}}}
        merged = lr.merge_notes(old, {"day": {"ask": []}, "problems": {"R1": {"title": "runner"}}}, NOW, {"R1"})
        self.assertEqual(merged["problems"]["R1"], {"title": "runner", "at": "2026-12-16T10:40:00Z"})
        self.assertNotIn("R2", merged["problems"])
        self.assertEqual(merged["day"], {"ask": ["a"]})  # an empty day keeps the last one

    def test_long_text_is_cut_at_a_word_and_never_inside_a_link(self):
        cut = lr._text("word " * 10 + "[#58122](https://github.com/sgl-project/sglang/pull/58122) more", 60)
        self.assertTrue(cut.endswith(" …"))
        self.assertNotIn("[#58", cut)


class TestRender(unittest.TestCase):
    def render(self, notes=None, pr_state=None, analysed=frozenset({1, 3, 99})):
        state = ledger_state(JOBS)
        return state, *lr.render(state, BY_ID, {}, notes or {}, NOW, "2026-12-16", pr_state, set(analysed))

    def test_the_markers_the_bot_reads_back(self):
        state, body, clusters, _ = self.render()
        ids = {p["group"] for p in state["problems"].values()}
        sections = problem_sections(extract_summary_from_body(f"<!-- daily-cross-workflow-summary:start -->\n{body}"
                                                              f"<!-- daily-cross-workflow-summary:end -->"))
        self.assertTrue(set(clusters) <= ids and set(clusters) <= set(sections))
        self.assertEqual(parse_job_cluster_comment(body), clusters)
        self.assertIn('"unclustered":[99]', body)
        self.assertIn("**⚠️ Not in the ledger yet**", body)
        self.assertIn(f"<!-- next-free-id: R{state['next_rid']} -->", body)

    def test_a_failed_job_of_main_the_ledger_has_not_read_is_listed_with_no_analysis(self):
        recent, old = (f"{NOW - timedelta(hours=h):%Y-%m-%dT%H:%M:%SZ}" for h in (1, 30))
        runs = {"500": {"workflow": "x.yml", "pr": 0, "updated_at": recent, "failed": {}, "failed_jobs": [555, 1]},  # passed on a re-run
                "501": {"workflow": "x.yml", "pr": 7, "updated_at": recent, "failed": {"556": "a PR's"}},
                "502": {"workflow": "x.yml", "pr": 0, "updated_at": old, "failed": {"557": "before the window"}},
                "503": {"workflow": "x.yml", "pr": 0, "updated_at": recent, "failed": {"558": "an older record"}}}
        self.assertEqual(lr.unread_jobs(runs, NOW), {555, 1, 558})
        body, _, _ = lr.render(ledger_state(JOBS), BY_ID, runs, {}, NOW, "2026-12-16", None, None, "", lr.unread_jobs(runs, NOW))
        line = next(x for x in body.splitlines() if "Not in the ledger yet" in x)
        self.assertEqual(re.findall(r"\d+", line.split(": ", 1)[1].split("):", 1)[1]), ["555", "558"])  # job 1 is read

    def test_clusters_take_every_job_analysed_or_not(self):
        _, body, clusters, _ = self.render(analysed={1})
        self.assertEqual(sorted(j for ids in clusters.values() for j in ids), [1, 3])
        self.assertIn('"unclustered":[]', body)

    def test_a_fix_and_a_suspect_are_shown_where_the_bot_reads_them(self):
        state = ledger_state(JOBS)
        rid = group_of(state, "test_a.py")
        sus = {"cluster": rid, "repo": "sgl-project/sglang", "pr": 133, "sha": SHA, "confidence": "HIGH", "evidence": "e"}
        notes = {"problems": {rid: {"title": "accept_lens_pool is gone", "fix": {"repo": "sgl-project/sglang", "number": 58122},
                                    "hypothesis": {"confidence": "HIGH", "text": "h.", "disconfirming": "none found"},
                                    "evidence": [EVIDENCE], "suspect": sus, "at": "2026-12-16T10:00:00Z"}}}
        body, _, _ = lr.render(state, BY_ID, {}, notes, NOW, "2026-12-16", lambda r, n: "open")
        self.assertEqual(parse_suspect_prs_comment(body), [])  # a job the notes did not cover holds it back
        notes["problems"][rid]["jobs"] = [1]
        body, clusters, suspects = lr.render(state, BY_ID, {}, notes, NOW, "2026-12-16", lambda r, n: "open")
        sec = problem_sections(body)[rid]
        self.assertEqual((sec["name"], sec["fix"], sec["fix_pr"]), ("accept_lens_pool is gone", True, 58122))
        (found,) = parse_suspect_prs_comment(body)
        self.assertEqual((found["pr"], found["fix_pr"]), (133, 58122))  # the suspect comment sees the fix
        # As the agent named it, merged early or not: the suspect comment checks it itself.
        early = prs_with({58122: {"state": "closed", "merged_at": "2026-12-16T02:00:00Z"}})
        body, _, _ = lr.render(state, BY_ID, {}, notes, NOW, "2026-12-16", early)
        self.assertEqual(parse_suspect_prs_comment(body)[0]["fix_pr"], 58122)
        # A fix the code found by file name is shown, but not handed to the suspect comment.
        del notes["problems"][rid]["fix"]
        next(p for p in state["problems"].values() if p["group"] == rid)["fix_pr"] = {"repo": "sgl-project/sglang", "number": 9, "source": "code"}
        body, _, _ = lr.render(state, BY_ID, {}, notes, NOW, "2026-12-16", lambda r, n: "open")
        self.assertIn("[#9]", body)
        self.assertIsNone(parse_suspect_prs_comment(body)[0]["fix_pr"])
        self.assertIn(f"[1]({EVIDENCE})", body)
        self.assertEqual(body.count("[#133]"), 0)  # the hypothesis text names the suspect, code adds no copy

    def test_a_closed_or_missing_fix_falls_back_or_is_none(self):
        state = ledger_state(JOBS[:1])
        (p,) = state["problems"].values()
        p["fix_pr"] = {"repo": "sgl-project/sglang", "number": 7, "source": "code"}
        notes = {"problems": {p["group"]: {"fix": {"repo": "sgl-project/sglang", "number": 8}}}}
        states = {7: "open", 8: "missing"}
        body, _, _ = lr.render(state, {1: JOBS[0]}, {}, notes, NOW, "2026-12-16", lambda r, n: states[n])
        self.assertIn("[#7]", body)
        states = {7: "closed", 8: "open"}
        body, _, _ = lr.render(state, {1: JOBS[0]}, {}, notes, NOW, "2026-12-16", lambda r, n: states[n])
        self.assertIn("[#8]", body)
        body, _, _ = lr.render(state, {1: JOBS[0]}, {}, notes, NOW, "2026-12-16", lambda r, n: "closed")
        self.assertIn("❌ none found", body)

    def test_cut_rows_still_name_their_files(self):
        failures = [(f"test/registered/m/test_{i}.py", "test_x", "ImportError: cannot import name 'q'") for i in range(6)]
        jobs = [job(1, failures)]
        state = ledger_state(jobs)
        rid = next(iter({p["group"] for p in state["problems"].values()}))
        notes = {"problems": {rid: {"title": "t", "at": "2026-12-16T10:00:00Z"}}}
        with mock.patch.object(lr, "TABLE_ROWS_MAX", 2):
            body, _, _ = lr.render(state, {1: jobs[0]}, {}, notes, NOW, "2026-12-16")
        text = "\n".join(problem_sections(body)[rid]["text"])
        self.assertTrue(all(f"test_{i}.py" in text for i in range(6)))

    def test_over_the_size_limit_every_problem_keeps_its_id_and_files(self):
        with mock.patch.object(lr, "SUMMARY_MAX_BYTES", 3500):
            state, body, clusters, _ = self.render()
        self.assertNotIn("Workflow drill-down", body)
        sections = problem_sections(body)
        self.assertTrue(set(clusters) <= set(sections))
        self.assertIn("test_a.py", "\n".join(sections[group_of(state, "test_a.py")]["text"]))
        self.assertIn("next-free-id", body)

    def test_past_the_last_size_level_new_problems_stay_longest(self):
        old = [job(10 + i, [(f"test/registered/m/test_{i}.py", "test_x", f"KeyError: '{i}'")], run=10 + i,
                   when="2026-12-13T03:00:00Z") for i in range(12)]
        today = [job(30 + i, [(f"test/registered/m/test_{i}.py", "test_x", f"KeyError: '{i}'")], run=30 + i) for i in range(12)]
        jobs = old + today + [job(60, [("test/registered/n/test_new.py", "test_n", "KeyError: 'n'")], run=60)]
        state = ledger_state(jobs)
        with mock.patch.object(lr, "SUMMARY_MAX_BYTES", 4000):
            body, _, _ = lr.render(state, {j["job_id"]: j for j in jobs}, {}, {}, NOW, "2026-12-16")
        self.assertIn("more problems than GitHub's size limit", body)
        self.assertIn(group_of(state, "test_new.py"), problem_sections(body))

    def test_the_agents_day_status_holds_only_today(self):
        notes = {"day": {"status": "GREEN"}, "day_at": "2026-12-14T10:00:00Z"}
        _, body, _, _ = self.render(notes)
        self.assertIn("🔴 RED", body)  # a new problem today, and the GREEN is two days old


class TestMonoChecks(unittest.TestCase):
    """sgl-amd-mono checks that failed with no test named: shown as checks, never as tests or a pass."""

    def test_a_failed_check_is_shown_as_one(self):
        checks = [("", "check server-startup", "TP1: the server did not start: TypeError: Downcast failed."),
                  ("test/e2e/test_q.py", "TestQ.test_a", "AssertionError: x")]
        jobs = [job(1, checks, name="nightly (qwen38_flash_next)", workflow="sgl-project/sgl-amd-mono/nightly-amd.yml")]
        for j in jobs:
            j["repo"] = "sgl-project/sgl-amd-mono"
        body, _, _ = lr.render(ledger_state(jobs), {1: jobs[0]}, {}, {}, NOW, "2026-12-16")
        self.assertIn("`nightly (qwen38_flash_next)`: check `server-startup` fails", body)
        self.assertIn("| — | `check server-startup` |", body)
        self.assertIn("| 1 in `test_q.py`; `check server-startup` |", body)  # the drill-down counts tests apart
        # A check that only says the server did not start is named after the one that says why.
        jobs[0]["failures"][1:] = [{"file": "", "name": "check server-accuracy", "error": "gsm8k: monokernels on: server did not start",
                                    "context": ""}]
        body, _, _ = lr.render(ledger_state(jobs), {1: jobs[0]}, {}, {}, NOW, "2026-12-16")
        self.assertIn("`nightly (qwen38_flash_next)`: check `server-startup` fails (and 1 more)", body)

    def test_a_pr_test_that_stopped_at_a_check_is_no_run_of_the_checks_after_it(self):
        run = {"status": "completed", "conclusion": "failure", "passed": [], "failed": {"1": "test (glm53)"}}
        check = [{"file": "", "name": "check server-startup", "error": "x"}]
        pr_test = {"conclusion": "failure", "failures": check, "workflow": "sgl-project/sgl-amd-mono/pr-test-amd.yml", "pr": 266}
        self.assertFalse(lr._did_not_fail(run, "test (glm53)", {1: pr_test}))
        # The nightly runs every check, but one of the tested code that named no test may not have run its tests;
        # the image's own code stops nothing.
        nightly = {"conclusion": "failure", "failures": check, "workflow": "sgl-project/sgl-amd-mono/nightly-amd.yml", "pr": 0}
        self.assertFalse(lr._did_not_fail(run, "test (glm53)", {1: nightly}))
        image = [{"file": "", "name": "check image-baked-mono-server-startup", "error": "x", "context": "image-baked-mono-server-startup"},
                 {"file": "test/e2e/test_b.py", "name": "test_b", "error": "x"}]
        self.assertTrue(lr._did_not_fail(run, "test (glm53)", {1: {**nightly, "failures": image}}))
        self.assertFalse(lr._did_not_fail(run, "test (glm53)", {1: {**nightly, "failures": image, "missing": 1}}))

    def test_log_text_in_a_cell_ends_no_marker_and_mentions_no_one(self):
        self.assertEqual(lr._cell("KeyError: --> <!-- @bingxche"), "KeyError: --&gt; &lt;!-- @\u200bbingxche")


class TestWorkflowRows(unittest.TestCase):
    def run_rec(self, rid, created, failed, *, wf="pr-test-amd.yml", status="completed", pr=0, rocm=("rocm10",)):
        return {"id": rid, "workflow": wf, "created_at": created, "updated_at": created, "status": status,
                "conclusion": "failure" if failed else "success", "url": f"https://x/{rid}", "pr": pr,
                "jobs": {"total": 10, "passed": 10 - failed, "failed": failed, "cancelled": 0, "skipped": 0,
                         "running": 0, "queued": 0}, "rocm": list(rocm)}

    def test_trend_and_change_from_yesterday(self):
        runs = {1: self.run_rec(1, "2026-12-14T01:00:00Z", 3), 2: self.run_rec(2, "2026-12-15T01:00:00Z", 5),
                3: self.run_rec(3, "2026-12-16T01:00:00Z", 2), 4: self.run_rec(4, "2026-12-16T09:00:00Z", 0, status="queued")}
        row = next(r for r in lr.workflow_rows(runs, NOW, {}) if r.startswith("| pr-test-amd |"))
        self.assertIn("3·5·2 (Dec 14–Dec 16)", row)
        self.assertIn("-3 (better)", row)
        self.assertIn("(pending)", row)

    def test_a_per_pr_workflow_has_no_trend(self):
        wf = "sgl-project/sgl-amd-mono/pr-test-amd.yml"
        runs = {i: self.run_rec(i, f"2026-12-16T0{i}:00:00Z", i % 2, wf=wf, pr=300 + i) for i in range(1, 5)}
        row = next(r for r in lr.workflow_rows(runs, NOW, {}) if "sgl-amd-mono pr-test-amd" in r)
        self.assertIn("#301", row)
        self.assertTrue(row.endswith("| 38 | 2 | — | — |"))


def prs_with(pulls, files=None):
    """A PR reader that knows these PRs (number -> the PR as GitHub has it) and their files."""
    prs = lr._PRs("t")
    prs.pulls = {n if isinstance(n, tuple) else (lr.REPO, n): p for n, p in pulls.items()}
    prs.changed = {n if isinstance(n, tuple) else (lr.REPO, n): f for n, f in (files or {}).items()}
    return prs


class TestFixChecks(unittest.TestCase):
    """The fix shown is the PR the agent named, checked by code: it exists, is open or was not in a
    run that still failed, and the line says what ties it to the problem; else the ledger's lead,
    shown as a possible fix."""

    def view(self, state, name="test_a.py"):
        return next(v for v in lr.views(state, BY_ID, NOW) if any(f.endswith(name) for f in v["files"]))

    def test_a_fix_merged_before_a_run_that_still_failed_did_not_fix_it(self):
        v = self.view(ledger_state(JOBS))  # test_a last failed in the run created Dec 16 03:00
        note = {"fix": {"repo": lr.REPO, "number": 8}}
        early = prs_with({8: {"state": "closed", "merged_at": "2026-12-16T02:00:00Z"}})
        self.assertEqual(lr._fix(v, note, early), (None, ""))
        self.assertEqual(lr._dropped(v, note, early), "[#8](https://github.com/sgl-project/sglang/pull/8), which the agent "
                                                      "named, was merged before a run that still failed")
        fix, state = lr._fix(v, note, prs_with({8: {"state": "closed", "merged_at": "2026-12-16T05:00:00Z"}}))
        self.assertEqual((fix["number"], fix["by"], state), (8, "agent", "merged"))
        self.assertEqual(lr._dropped(v, note, prs_with({8: {"state": "open"}})), "")
        for gone in ({"state": "closed"}, {}):  # closed unmerged, or no such PR
            self.assertEqual(lr._fix(v, note, prs_with({8: gone})), (None, ""))
        # Not told where the runs did not test that repo's main: a PR test (its branch can lack a
        # fix main had first), a step that ran the image's code, the Miles tests, another repo.
        for incs in ([{**i, "pr": 5} for i in v["incidents"]], [{**i, "context": "Run benchmark"} for i in v["incidents"]],
                     [{**i, "workflows": ["nightly-test-amd-miles-rocm10.yml"]} for i in v["incidents"]]):
            self.assertEqual(lr._fix({**v, "incidents": incs}, note, early)[0]["number"], 8)
        aiter = {"fix": {"repo": "ROCm/aiter", "number": 8}}
        self.assertEqual(lr._fix(v, aiter, prs_with({("ROCm/aiter", 8): {"state": "closed", "merged_at": "2026-12-16T02:00:00Z"}}))[0]["repo"],
                         "ROCm/aiter")
        # The ledger's lead when the agent named none, or one that is no fix; the next lead when
        # the first is no fix either (the ledger problems under one ID can each have one).
        leads = [{"repo": lr.REPO, "number": n, "source": "code"} for n in (7, 9)]
        v = {**v, "fix": leads[0], "leads": leads}
        prs = prs_with({8: {"state": "closed", "merged_at": "2026-12-16T02:00:00Z"},
                        7: {"state": "closed", "merged_at": "2026-12-16T01:00:00Z"}, 9: {"state": "open"}})
        fix, state = lr._fix(v, note, prs)
        self.assertEqual((fix["number"], fix["by"], state), (9, "code", "open"))
        # A found one the agent's fix note names was judged by it: R272's "radixark/miles#5315, which
        # code matched on its test file, changes a Miles parity test, not this encoder".
        judged = {"fix_note": "No fix found: [#9](https://github.com/sgl-project/sglang/pull/9), which code matched, "
                              "changes another test. #90 does not either."}
        self.assertEqual(lr._fix(v, judged, prs), (None, ""))

    def test_what_ties_a_fix_to_its_problem(self):
        state = ledger_state(JOBS)
        vs = lr.views(state, BY_ID, NOW)
        a = group_of(state, "test_a.py")
        traced = {k: ["python/sglang/srt/pool.py"] for k in next(v for v in vs if v["id"] == a)["incident_keys"]}
        for pull, files, paths, want in (({"title": "x"}, ["test/registered/a/test_a.py"], {}, "changes `test_a.py`"),
                                         ({"title": "x"}, ["python/sglang/srt/pool.py", "README.md"], traced, "changes `pool.py`"),
                                         ({"title": "Fix test_a on ROCm", "body": None}, ["python/x.py"], {}, "names `test_a.py`"),
                                         ({"title": "Bump the image", "body": "the new aiter"}, ["docker/rocm.Dockerfile"], traced, "")):
            problems = {a: {"fix": {"repo": lr.REPO, "number": 8}}}
            lr.link_fixes(problems, [a], vs, paths, prs_with({8: pull}, {8: files}))
            self.assertEqual(problems[a]["fix"]["linked"], want, pull)
        # Left unset when it cannot be told: no traceback read to compare, a PR not read, a fix in
        # another repo, a note not written this run.
        aiter = ("ROCm/aiter", 8)
        for fix, written, paths, prs in (({"repo": lr.REPO, "number": 8}, [a], {}, prs_with({8: {"title": "x"}}, {8: ["docker/x"]})),
                                         ({"repo": lr.REPO, "number": 8}, [a], traced, prs_with({8: {"title": "x"}}, {8: None})),
                                         ({"repo": "ROCm/aiter", "number": 8}, [a], traced, prs_with({aiter: {"title": "x"}}, {aiter: ["x"]})),
                                         ({"repo": lr.REPO, "number": 8}, [], traced, prs_with({8: {"title": "x"}}, {8: ["x"]}))):
            problems = {a: {"fix": fix}}
            lr.link_fixes(problems, written, vs, paths, prs)
            self.assertNotIn("linked", problems[a]["fix"])
        problems = {a: {"fix": {"repo": lr.REPO, "number": 8}}}
        with mock.patch.object(lr, "LINK_SECS", -1):  # out of time
            lr.link_fixes(problems, [a], vs, traced, prs_with({8: {"title": "x"}}, {8: ["python/sglang/srt/pool.py"]}))
        self.assertNotIn("linked", problems[a]["fix"])

    def test_a_publish_reads_prs_within_its_time_and_a_renamed_file_counts(self):
        page = mock.Mock(status_code=200, json=lambda: [{"filename": "test/new.py", "previous_filename": "test/old.py"}])
        with mock.patch("requests.get", return_value=page):
            self.assertEqual(lr._PRs("t").files(lr.REPO, 8), ["test/new.py", "test/old.py"])
        prs = lr._PRs("t")
        prs.deadline = 0  # the publish's time for PRs is up: unknown, nothing asked
        with mock.patch("requests.get") as get:
            self.assertEqual((prs(lr.REPO, 8), prs.files(lr.REPO, 8)), ("", None))
        get.assert_not_called()

    def test_no_tie_is_told_from_another_repos_logs_or_for_problems_put_together(self):
        state = ledger_state(JOBS)
        vs = lr.views(state, BY_ID, NOW)
        a = group_of(state, "test_a.py")
        v = next(v for v in vs if v["id"] == a)
        prs = prs_with({8: {"title": "x"}}, {8: ["docker/rocm.Dockerfile"]})
        for view, traced in (({**v, "problems": v["problems"] + ["Pother"]}, {k: ["python/x.py"] for k in v["incident_keys"]}),
                             (v, {"sgl-project/sgl-amd-mono::test/a.py::t": ["python/x.py"]})):
            problems = {a: {"fix": {"repo": lr.REPO, "number": 8}}}
            lr.link_fixes(problems, [a], [view], traced, prs)
            self.assertNotIn("linked", problems[a]["fix"])

    def test_a_fix_prs_files_are_read_once_with_a_short_wait_or_not_at_all(self):
        page = lambda n: mock.Mock(status_code=200, json=lambda: [{"filename": f"f{i}.py"} for i in range(n)],
                                   raise_for_status=mock.Mock())
        with mock.patch("requests.get", side_effect=[page(3)]) as get:
            self.assertEqual(lr._PRs("t").files(lr.REPO, 8), ["f0.py", "f1.py", "f2.py"])
        self.assertEqual(get.call_args.kwargs["timeout"][1], 30)
        with mock.patch("requests.get", side_effect=[page(100)] * 3):  # 300 or more: not all of them, so not told
            self.assertIsNone(lr._PRs("t").files(lr.REPO, 8))
        import requests
        with mock.patch("requests.get", side_effect=requests.ReadTimeout("slow")) as get:
            prs = lr._PRs("t")
            self.assertIsNone(prs.files(lr.REPO, 8))
            self.assertIsNone(prs.files(lr.REPO, 8))
        self.assertEqual(get.call_count, 1)

    def test_the_fix_line_says_what_ties_it_and_a_lead_is_shown_as_one(self):
        state = ledger_state(JOBS)
        a, c = group_of(state, "test_a.py"), group_of(state, "test_c.py")
        notes = {"problems": {a: {"fix": {"repo": lr.REPO, "number": 8, "linked": "changes `pool.py`"}, "fix_note": "awaits review"}}}
        link = "[#8](https://github.com/sgl-project/sglang/pull/8)"
        body, _, _ = lr.render(state, BY_ID, {}, notes, NOW, "2026-12-16", prs_with({8: {"state": "open"}}), set())
        self.assertIn(f"**In-flight fix**: ✅ {link} (open; changes `pool.py`) — awaits review", body)
        self.assertIn("· ✅ fix open", body)
        self.assertIn("1 with a fix PR\n", body)
        notes["problems"][a]["fix"]["linked"] = ""
        body, _, _ = lr.render(state, BY_ID, {}, notes, NOW, "2026-12-16", prs_with({8: {"state": "open"}}), set())
        self.assertIn(f"✅ {link} (open; the agent's judgment: it changes none of the files the failing tests or their "
                      "traceback go through)", body)
        # The agent's fix was in a run that still failed: the ledger's lead is shown as a possible
        # fix, with why the agent's is not; the fix note about it is left out.
        for rid, number in ((a, 9), (c, 10)):
            next(p for p in state["problems"].values() if p["group"] == rid)["fix_pr"] = {"repo": lr.REPO, "number": number, "source": "code"}
        prs = prs_with({8: {"state": "closed", "merged_at": "2026-12-16T02:00:00Z"}, 9: {"state": "open"}, 10: {"state": "open"}})
        body, _, _ = lr.render(state, BY_ID, {}, notes, NOW, "2026-12-16", prs, set())
        self.assertIn("**In-flight fix**: ⚠️ possible: [#9](https://github.com/sgl-project/sglang/pull/9) (open; it names or "
                      f"changes a failing test file; no agent named it) · {link}, which the agent named, was merged before a "
                      "run that still failed", body)
        self.assertNotIn("awaits review", body)
        self.assertIn("· ⚠️ possible fix open", body)
        self.assertIn("| ⚠️ [#10](https://github.com/sgl-project/sglang/pull/10) |", body)  # the quiet table
        self.assertIn("0 with a fix PR · 1 with a possible one", body)


class TestSteps(unittest.TestCase):
    def store(self, d):
        st = ledger.LocalStore(d)
        st.put("jobs/2026-12-16.json", {str(j["job_id"]): j for j in JOBS if j["completed_at"].startswith("2026-12-16")}, None, "")
        st.put("jobs/2026-12-10.json", {"2": JOBS[1]}, None, "")
        st.put("problems.json", ledger_state(JOBS), None, "")
        return st

    def patched(self):
        return mock.patch.multiple(lr, report_day=mock.Mock(return_value=("2026-12-16", None)), evidence_context=mock.Mock(return_value=("", set())),
                                   _shadow_issue=mock.Mock(return_value=None), pr_state_reader=mock.Mock(return_value=None))

    def test_the_agent_runs_only_when_todays_jobs_changed(self):
        with tempfile.TemporaryDirectory() as d:
            st = self.store(d)
            out = Path(d) / "out.json"
            raw = {"problems": {}, "day": {"ask": ["a"]}}
            with mock.patch.object(lr, "run_notes_agent", return_value=raw) as agent, self.patched():
                self.assertEqual(lr.notes_step("t", "b/r", st, NOW, out), 0)
                lr.publish_step("t", "b/r", st, NOW, out, "local", "")
                self.assertEqual(lr.notes_step("t", "b/r", st, NOW, out), 0)
                self.assertEqual(agent.call_count, 1)  # same jobs: the notes stand
            self.assertTrue(json.loads(out.read_text())["unchanged"])
            self.assertEqual(st.get("notes.json")[0]["day"]["ask"], ["a"])

    def test_the_fix_the_agent_names_is_kept_with_what_ties_it(self):
        with tempfile.TemporaryDirectory() as d:
            st = self.store(d)
            rid = group_of(st.get("problems.json")[0], "test_a.py")
            out = Path(d) / "out.json"
            raw = {"problems": {rid: {"title": "t", "fix": {"repo": lr.REPO, "pr": 8}}}, "day": {"ask": ["a"]}}
            prs = prs_with({8: {"state": "open", "title": "x"}}, {8: ["test/registered/a/test_a.py"]})
            with mock.patch.object(lr, "run_notes_agent", return_value=raw), self.patched(), \
                    mock.patch.object(lr, "pr_state_reader", return_value=prs):
                self.assertEqual(lr.notes_step("t", "b/r", st, NOW, out), 0)
                lr.publish_step("t", "b/r", st, NOW, out, "local", "")
            self.assertEqual(st.get("notes.json")[0]["problems"][rid]["fix"]["linked"], "changes `test_a.py`")

    def test_a_failed_notes_step_still_publishes_the_facts_with_a_notice(self):
        with tempfile.TemporaryDirectory() as d:
            st = self.store(d)
            out = Path(d) / "out.json"
            with mock.patch.object(lr, "run_notes_agent", side_effect=RuntimeError("timeout")), self.patched():
                self.assertEqual(lr.notes_step("t", "b/r", st, NOW, out), 1)
                body, _, error = lr.publish_step("t", "b/r", st, NOW, out, "local", "")
            self.assertIn("timeout", error)
            self.assertIn("test_a.py", body)
            with self.patched(), mock.patch.object(lr, "load_all", side_effect=OSError("ledger unreadable")):
                self.assertEqual(lr.notes_step("t", "b/r", st, NOW, out), 1)  # a crash before the agent says so too
            self.assertIn("ledger unreadable", json.loads(out.read_text())["error"])
            with self.patched():
                _, _, error = lr.publish_step("t", "b/r", st, NOW, Path(d) / "none.json", "local", "")
            self.assertIn("left no notes", error)

    def test_with_no_analyses_the_jobs_not_read_come_from_the_ledgers_runs(self):
        with tempfile.TemporaryDirectory() as d:
            st = self.store(d)
            st.put("runs/2026-12-16.json", {"900": {"workflow": "x.yml", "pr": 0, "updated_at": "2026-12-16T10:00:00Z",
                                                    "failed": {}, "failed_jobs": [555]}}, None, "")
            out = Path(d) / "out.json"
            out.write_text(json.dumps({"raw": {"day": {"ask": ["a"]}}, "seen": {}, "inputs": []}))
            for analyses in (False, True):
                with mock.patch.multiple(lr, report_day=mock.Mock(return_value=("2026-12-16", 5)), evidence_context=mock.Mock(return_value=("", set())),
                                         _shadow_issue=mock.Mock(return_value=None), pr_state_reader=mock.Mock(return_value=None)), \
                        mock.patch("daily_cross_workflow_summary.collect_workflow_analyses", return_value={}) as collect:
                    body, _, _ = lr.publish_step("t", "b/r", st, NOW, out, "print", "", analyses=analyses)
                # JOB_ANALYSES=off reads no comment of the issue; on, the analyses alone say what failed, as before.
                self.assertEqual((collect.called, "Not in the ledger yet" in body, "555" in body), (analyses, not analyses, not analyses))

    def test_the_publish_step_is_told_the_analyses_are_off(self):
        for flags, analyses in (([], True), (["--no-analysis"], False)):
            argv = ["ledger_render.py", "publish", "--mode", "print", "--local", "x", *flags]
            with mock.patch("sys.argv", argv), mock.patch.dict("os.environ", {"GH_PAT": "t"}), \
                    mock.patch.object(lr, "publish_step", return_value=("", [], "")) as publish, mock.patch("builtins.print"):
                self.assertEqual(lr.main(), 0)
            self.assertEqual(publish.call_args.kwargs["analyses"], analyses)

    def test_print_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            st = self.store(d)
            out = Path(d) / "out.json"
            out.write_text(json.dumps({"raw": {"day": {"ask": ["a"]}}, "seen": {}, "inputs": []}))
            with self.patched():
                lr.publish_step("t", "b/r", st, NOW, out, "print", "")
            self.assertIsNone(st.get("notes.json")[0])


class TestNotesBudget(unittest.TestCase):
    def setUp(self):
        self.patches = mock.patch.multiple(lr, report_day=mock.Mock(return_value=("2026-12-16", None)), evidence_context=mock.Mock(return_value=("", set())),
                                           _shadow_issue=mock.Mock(return_value=None), pr_state_reader=mock.Mock(return_value=None),
                                           NOTES_PARALLEL=1)  # one agent a run here; TestNotesBatches runs several
        self.patches.start()
        self.addCleanup(self.patches.stop)
        # Never a real checkout or worktree: the agent is mocked.
        for name in ("ensure_sglang_repo", "create_agent_worktree", "remove_agent_worktree"):
            p = mock.patch(f"utils.{name}", return_value=Path("wt"))
            p.start()
            self.addCleanup(p.stop)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.st, self.out, self.jobs = ledger.LocalStore(d.name), Path(d.name) / "out.json", []

    def add(self, *jobs):
        """Jobs the ledger read, and its problems rebuilt as a tick would (display IDs kept)."""
        self.jobs += jobs
        days = {}
        for j in self.jobs:
            days.setdefault(j["completed_at"][:10], {})[str(j["job_id"])] = j
        for day, recs in days.items():
            self.st.put(f"jobs/{day}.json", recs, None, "")
        state, version = self.st.get("problems.json")
        if state is None:
            self.st.put("problems.json", ledger_state(self.jobs), None, "")
        else:
            incs = ledger.build_incidents(self.jobs)
            state.update(incidents=incs, problems=ledger.group_problems(incs, state["problems"]))
            ledger.assign_groups(state)
            self.st.put("problems.json", state, version, "")

    def rid(self, name):
        return group_of(self.st.get("problems.json")[0], name)

    def run_at(self, when, raw=None, error=None):
        """One tick's notes and publish steps; the IDs the agent was asked to write notes for, or
        None when it was not run."""
        agent = mock.Mock(side_effect=error) if error else mock.Mock(return_value=raw or {"day": {}})
        with mock.patch.object(lr, "run_notes_agent", agent):
            lr.notes_step("t", "b/r", self.st, when, self.out)
            lr.publish_step("t", "b/r", self.st, when, self.out, "local", "")
        if not agent.called:
            return None
        return set(re.findall(r"^## (R\d+) .*notes asked this run", agent.call_args[0][0]["problems.md"], re.M))

    def failing(self, i, when, first="2026-12-15T08:00:00Z", name=None):
        """A job failing test_<i>.py; with *first*, the problem's earlier job too (a continuing problem)."""
        f = [(f"test/registered/m/test_{name or i}.py", "test_x", f"KeyError: '{name or i}'")]
        return [job(1000 + i, f, run=1000 + i, when=first)] * bool(first) + [job(i, f, run=i, when=when)]

    def test_only_changed_problems_are_asked_and_the_rest_wait(self):
        self.add(*[job(i, [(f"test/registered/m/test_{i}.py", "test_x", f"KeyError: '{i}'")], run=i) for i in range(1, 5)])
        with mock.patch.object(lr, "NOTES_PROBLEMS_PER_RUN", 3):
            self.assertEqual(len(self.run_at(NOW)), 3)
            self.assertEqual(len(self.run_at(LATER)), 1)  # the one left over
            self.assertIsNone(self.run_at(LATER + timedelta(minutes=1)))  # nothing changed since
        self.assertTrue(json.loads(self.out.read_text())["unchanged"])

    def test_the_longest_waiting_problem_goes_before_ones_that_fail_again(self):
        self.add(*[j for i in (1, 2, 3) for j in self.failing(i, f"2026-12-16T0{3 + i}:00:00Z")])
        with mock.patch.object(lr, "NOTES_PROBLEMS_PER_RUN", 2):
            self.assertEqual(self.run_at(NOW), {self.rid("test_1.py"), self.rid("test_2.py")})
            # The first two fail again, with more jobs today than the third: it still goes first.
            self.add(*[job(30 + i, [(f"test/registered/m/test_{i}.py", "test_x", f"KeyError: '{i}'")], run=30 + i,
                           when="2026-12-16T11:00:00Z") for i in (1, 2)])
            self.assertIn(self.rid("test_3.py"), self.run_at(LATER))

    def test_a_problem_left_for_later_keeps_what_was_covered(self):
        self.add(*self.failing(1, "2026-12-16T05:00:00Z"), *self.failing(2, "2026-12-16T09:00:00Z", first=None))
        cont, new1 = self.rid("test_1.py"), self.rid("test_2.py")
        with mock.patch.object(lr, "NOTES_PROBLEMS_PER_RUN", 1):
            self.assertEqual(self.run_at(NOW), {new1})  # a new problem first
            self.add(job(30, [("test/registered/m/test_2.py", "test_x", "KeyError: '2'")], run=30, when="2026-12-16T11:00:00Z"),
                     *self.failing(3, "2026-12-16T11:10:00Z", first=None))
            self.assertEqual(self.run_at(LATER), {self.rid("test_3.py")})
            # The continuing one waited longest; the first new one was written about and failed again later.
            self.assertEqual(self.run_at(LATER + timedelta(hours=1)), {cont})

    def test_a_split_has_the_ids_it_changed_asked_again_unless_the_agent_wrote_them(self):
        for written in (False, True):
            with self.subTest(written=written):
                self.setUp()
                self.add(*JOBS)
                a, b = self.rid("test_a.py"), self.rid("test_b.py")
                state, version = self.st.get("problems.json")
                lr.apply_regroup(state, [{"from": [b], "into": a}])
                self.st.put("problems.json", state, version, "")
                note = {a: {"title": "test_b.py ValueError", "hypothesis": {"confidence": "LOW", "text": "h."}}} if written else {}
                self.run_at(NOW, {"day": {}, "problems": note, "split": [{"from": a, "files": ["test_a.py"], "why": "another cause"}]})
                new = self.rid("test_a.py")
                self.assertNotEqual(new, a)
                self.assertEqual(self.run_at(LATER), {new} if written else {new, a})

    def test_a_problem_the_ledger_split_since_its_notes_is_asked_again(self):
        self.add(*JOBS)
        a, b = self.rid("test_a.py"), self.rid("test_b.py")
        state, version = self.st.get("problems.json")
        lr.apply_regroup(state, [{"from": [b], "into": a}])
        self.st.put("problems.json", state, version, "")
        self.assertEqual(self.run_at(NOW), {a})
        state, version = self.st.get("problems.json")  # a tick gives test_b's failures an ID of their own
        next(p for p in state["problems"].values() if "test_b.py" in p["incidents"][0])["group"] = "R800"
        self.st.put("problems.json", state, version, "")
        self.assertEqual(self.run_at(LATER), {a, "R800"})
        self.assertIsNone(self.run_at(LATER + timedelta(minutes=5)))

    def test_an_id_whose_covered_jobs_moved_to_another_is_asked_again(self):
        self.add(*JOBS)
        a, b = self.rid("test_a.py"), self.rid("test_b.py")
        state, version = self.st.get("problems.json")
        lr.apply_regroup(state, [{"from": [b], "into": a}])
        self.st.put("problems.json", state, version, "")
        self.assertEqual(self.run_at(NOW), {a})
        # A split that only added the file its exception was raised in leaves the ID's keys as they were.
        notes, version = self.st.get("notes.json")
        state, _ = self.st.get("problems.json")
        notes["shapes"][a] = sorted(next(p for p in state["problems"].values() if "test_a.py" in p["incidents"][0])["incidents"])
        self.st.put("notes.json", notes, version, "")
        state, version = self.st.get("problems.json")
        next(p for p in state["problems"].values() if "test_b.py" in p["incidents"][0])["group"] = "R800"
        self.st.put("problems.json", state, version, "")
        self.assertEqual(self.run_at(LATER), {a, "R800"})  # its note may be about the part that left

    def test_an_id_whose_covered_jobs_moved_holds_its_suspect_and_stays_asked_while_it_waits(self):
        self.add(*JOBS)
        a, b = self.rid("test_a.py"), self.rid("test_b.py")
        state, version = self.st.get("problems.json")
        lr.apply_regroup(state, [{"from": [b], "into": a}])
        self.st.put("problems.json", state, version, "")
        sus = {"cluster": a, "repo": "sgl-project/sglang", "pr": 133, "sha": SHA, "confidence": "HIGH", "evidence": "e"}
        raw = {"day": {}, "problems": {a: {"title": "t", "hypothesis": {"confidence": "HIGH", "text": "h."},
                                           "evidence": [EVIDENCE], "suspect": sus}}}

        def tick(when, raw=None):
            with mock.patch.object(lr, "NOTES_PROBLEMS_PER_RUN", 1), \
                    mock.patch.object(lr, "run_notes_agent", return_value=raw or {"day": {}}):
                lr.notes_step("t", "b/r", self.st, when, self.out)
                asked = json.loads(self.out.read_text()).get("asked")
                body, _, _ = lr.publish_step("t", "b/r", self.st, when, self.out, "local", "")
            return asked, [s["pr"] for s in parse_suspect_prs_comment(body)]
        self.assertEqual(tick(NOW, raw), ([a], [133]))
        notes, version = self.st.get("notes.json")  # a split that left the ID's keys as they were
        state, _ = self.st.get("problems.json")
        notes["shapes"][a] = sorted(next(p for p in state["problems"].values() if "test_a.py" in p["incidents"][0])["incidents"])
        self.st.put("notes.json", notes, version, "")
        state, version = self.st.get("problems.json")
        next(p for p in state["problems"].values() if "test_b.py" in p["incidents"][0])["group"] = "R800"
        self.st.put("problems.json", state, version, "")
        self.add(job(5, [("test/registered/d/test_d.py", "test_w", "KeyError: 'd'")], run=5, when="2026-12-16T11:00:00Z"))
        self.assertEqual(tick(LATER), ([self.rid("test_d.py")], []))  # a new problem first; its suspect waits
        self.assertEqual(tick(LATER + timedelta(minutes=10))[0], [a])

    def test_an_id_whose_covered_job_moved_to_a_quiet_id_stays_asked_while_it_waits(self):
        self.add(*JOBS, job(6, [("test/registered/a/test_a.py", "TestA.test_x", "AttributeError: no 'accept_lens_pool'")],
                            run=6, when="2026-12-16T10:00:00Z"))
        a, b = self.rid("test_a.py"), self.rid("test_b.py")
        state, version = self.st.get("problems.json")
        lr.apply_regroup(state, [{"from": [b], "into": a}])
        self.st.put("problems.json", state, version, "")
        self.assertEqual(self.run_at(NOW), {a})
        notes, version = self.st.get("notes.json")  # a split that left the ID's keys as they were
        state, _ = self.st.get("problems.json")
        notes["shapes"][a] = sorted(next(p for p in state["problems"].values() if "test_a.py" in p["incidents"][0])["incidents"])
        self.st.put("notes.json", notes, version, "")
        state, version = self.st.get("problems.json")
        next(p for p in state["problems"].values() if "test_b.py" in p["incidents"][0])["group"] = "R800"
        self.st.put("problems.json", state, version, "")
        self.add(job(5, [("test/registered/d/test_d.py", "test_w", "KeyError: 'd'")], run=5, when="2026-12-17T05:00:00Z"))
        day2 = datetime(2026, 12, 17, 6, 0, tzinfo=timezone.utc)  # test_b failed over a day ago: R800 is quiet
        with mock.patch.object(lr, "NOTES_PROBLEMS_PER_RUN", 1):
            self.assertEqual(self.run_at(day2), {self.rid("test_d.py")})
            self.assertEqual(self.run_at(day2 + timedelta(minutes=10)), {a})

    def test_an_id_whose_note_was_written_on_a_job_that_moved_after_the_day_left_it_is_asked_again(self):
        self.add(*JOBS, job(6, [("test/registered/a/test_a.py", "TestA.test_x", "AttributeError: no 'accept_lens_pool'")],
                            run=6, when="2026-12-16T10:00:00Z"))
        a, b = self.rid("test_a.py"), self.rid("test_b.py")
        state, version = self.st.get("problems.json")
        lr.apply_regroup(state, [{"from": [b], "into": a}])
        self.st.put("problems.json", state, version, "")
        self.assertEqual(self.run_at(NOW, {"day": {}, "problems": {a: {"title": "t", "hypothesis": {"confidence": "LOW", "text": "h."}}}}), {a})
        self.add(job(5, [("test/registered/d/test_d.py", "test_w", "KeyError: 'd'")], run=5, when="2026-12-17T05:00:00Z"))
        day2 = datetime(2026, 12, 17, 6, 0, tzinfo=timezone.utc)
        self.assertEqual(self.run_at(day2), {self.rid("test_d.py")})  # jobs 1 and 3 left the day, and the inputs
        notes, version = self.st.get("notes.json")  # a split that left the ID's keys as they were
        state, _ = self.st.get("problems.json")
        notes["shapes"][a] = sorted(next(p for p in state["problems"].values() if "test_a.py" in p["incidents"][0])["incidents"])
        self.st.put("notes.json", notes, version, "")
        state, version = self.st.get("problems.json")
        next(p for p in state["problems"].values() if "test_b.py" in p["incidents"][0])["group"] = "R800"
        self.st.put("problems.json", state, version, "")
        self.assertEqual(self.run_at(day2 + timedelta(minutes=10)), {a})  # its note, written on job 3, holds its suspect

    def test_a_job_read_again_since_the_notes_asks_again_and_holds_the_suspect(self):
        self.add(*JOBS)
        a = self.rid("test_a.py")
        self.assertEqual(self.run_at(NOW), {a, self.rid("test_b.py")})
        jobs = dict(self.st.get("jobs/2026-12-16.json")[0])
        jobs["1"] = {**jobs["1"], "reread_at": "2026-12-16T11:00:00Z"}
        self.st.put("jobs/2026-12-16.json", jobs, None, "")
        v = next(v for v in lr.views(self.st.get("problems.json")[0], {1: jobs["1"]}, LATER) if v["id"] == a)
        self.assertFalse(lr.judged(v, {"jobs": [1], "at": "2026-12-16T10:40:00Z"}, {}))
        self.assertEqual(self.run_at(LATER), {a})

    def test_a_deferred_problem_read_again_stays_changed_and_notes_date_from_the_reading(self):
        self.add(*JOBS)
        a = self.rid("test_a.py")
        self.run_at(NOW)
        jobs = dict(self.st.get("jobs/2026-12-16.json")[0])
        jobs["1"] = {**jobs["1"], "reread_at": "2026-12-16T11:00:00Z"}
        jobs["3"] = {**jobs["3"], "reread_at": "2026-12-16T11:00:00Z"}
        self.st.put("jobs/2026-12-16.json", jobs, None, "")
        with mock.patch.object(lr, "NOTES_PROBLEMS_PER_RUN", 1):
            first = self.run_at(LATER)
            second = self.run_at(LATER + timedelta(minutes=10))
        self.assertEqual(len(first | second), 2)  # the one left for later is still asked
        notes = self.st.get("notes.json")[0]
        self.assertTrue(all(n["at"] <= f"{LATER + timedelta(minutes=10):%Y-%m-%dT%H:%M:%SZ}" for n in notes["problems"].values()))

    def test_a_long_problem_shows_its_newest_rows(self):
        self.add(*[job(100 + i, [("test/registered/m/test_m.py", "test_x", "KeyError: 'm'")], run=100 + i,
                       when=f"2026-12-16T{i // 2:02d}:{30 * (i % 2):02d}:00Z") for i in range(18)])
        with mock.patch.object(lr, "run_notes_agent", return_value={"day": {}}) as agent:
            lr.notes_step("t", "b/r", self.st, NOW, self.out)
        text = agent.call_args[0][0]["problems.md"]
        self.assertIn("… 3 earlier rows", text)
        self.assertIn("runs/117", text)
        self.assertNotIn("runs/100)", text)

    def test_a_written_id_covers_only_the_jobs_the_agent_saw(self):
        self.add(*JOBS)
        a = self.rid("test_a.py")
        sus = {"cluster": a, "repo": "sgl-project/sglang", "pr": 133, "sha": SHA, "confidence": "HIGH", "evidence": "e"}
        raw = {"day": {}, "problems": {a: {"title": "t", "hypothesis": {"confidence": "HIGH", "text": "h."},
                                           "evidence": [EVIDENCE], "suspect": sus}}}
        with mock.patch.object(lr, "run_notes_agent", return_value=raw):
            lr.notes_step("t", "b/r", self.st, NOW, self.out)
        # The ledger reads another failure of it before the notes are published.
        self.add(job(9, [("test/registered/a/test_a.py", "TestA.test_x", "AttributeError: no 'accept_lens_pool'")],
                     run=9, when="2026-12-16T10:00:00Z"))
        body, _, _ = lr.publish_step("t", "b/r", self.st, NOW, self.out, "local", "")
        self.assertEqual(parse_suspect_prs_comment(body), [])  # held back until the agent saw job 9
        self.assertEqual(self.st.get("notes.json")[0]["problems"][a]["jobs"], [1])
        # Asked about job 9, the agent leaves no usable note: the suspect stays held back.
        self.assertEqual(self.run_at(LATER, {"day": {}, "problems": {}}), {a})
        body, _, _ = lr.publish_step("t", "b/r", self.st, LATER, self.out, "local", "")
        self.assertEqual(parse_suspect_prs_comment(body), [])

    def test_the_days_notes_are_renewed_when_a_problem_leaves_today_or_turns_continuing(self):
        self.add(*JOBS)
        self.assertIsNotNone(self.run_at(NOW))
        self.assertIsNone(self.run_at(LATER))
        # test_a's only job leaves the window while the agent runs: renewed at the next tick.
        self.add(job(50, [("test/registered/d/test_d.py", "test_d", "KeyError: 'd'")], run=50, when="2026-12-17T02:00:00Z"))
        with mock.patch.object(lr, "run_notes_agent", return_value={"day": {}}):
            lr.notes_step("t", "b/r", self.st, datetime(2026, 12, 17, 2, 50, tzinfo=timezone.utc), self.out)
            lr.publish_step("t", "b/r", self.st, datetime(2026, 12, 17, 3, 20, tzinfo=timezone.utc), self.out, "local", "")
        self.assertEqual(self.run_at(datetime(2026, 12, 17, 3, 30, tzinfo=timezone.utc)), set())
        # A new problem turns continuing a day after its first failure.
        self.setUp()
        self.add(*self.failing(5, "2026-12-16T09:00:00Z", first=None), *self.failing(6, "2026-12-16T20:00:00Z", first=None, name=5))
        self.assertIsNotNone(self.run_at(datetime(2026, 12, 17, 1, 0, tzinfo=timezone.utc)))
        self.assertIsNone(self.run_at(datetime(2026, 12, 17, 2, 0, tzinfo=timezone.utc)))
        self.assertEqual(self.run_at(datetime(2026, 12, 17, 9, 30, tzinfo=timezone.utc)), set())

    def test_a_rerun_of_an_older_publish_keeps_the_newer_notes_and_their_day(self):
        self.add(*JOBS)
        older, newer = Path(self.out.parent) / "older.json", Path(self.out.parent) / "newer.json"
        for path, at, day, ask in ((older, "2026-12-16T09:00:00Z", "2026-12-15", "old"), (newer, "2026-12-16T10:00:00Z", "2026-12-16", "new")):
            path.write_text(json.dumps({"at": at, "date": day, "raw": {"day": {"ask": [ask]}}, "seen": {}, "inputs": [day]}))
        with mock.patch.object(lr, "publish_shadow") as publish:
            lr.publish_step("t", "b/r", self.st, NOW, newer, "shadow", "")
            kept = self.st.get("notes.json")[0]
            lr.publish_step("t", "b/r", self.st, NOW, older, "shadow", "")
            self.assertEqual(self.st.get("notes.json")[0], kept)
            self.assertEqual(publish.call_args[0][2], "2026-12-16")  # not the older notes' day
            lr.publish_step("t", "b/r", self.st, LATER, newer, "shadow", "")  # the same run again: kept already
            self.assertEqual(self.st.get("notes.json")[0], kept)

    def test_only_a_run_that_asked_the_agent_counts_once_and_never_stops_the_facts(self):
        self.add(*JOBS)
        with mock.patch.object(lr, "load_all", side_effect=OSError("ledger unreadable")):
            lr.notes_step("t", "b/r", self.st, NOW, self.out)  # failed before the agent was asked
        lr.publish_step("t", "b/r", self.st, NOW, self.out, "local", "")
        self.assertNotIn("failures", self.st.get("notes.json")[0] or {})
        for at in ("2026-12-16T11:00:00Z", "2026-12-16T10:00:00Z"):  # the older one is a re-run
            self.out.write_text(json.dumps({"at": at, "date": "2026-12-16", "asked": [at], "error": "timed out"}))
            lr.publish_step("t", "b/r", self.st, LATER, self.out, "local", "")
        fails = self.st.get("notes.json")[0]["failures"]
        self.assertEqual((fails["count"], fails["ids"]), (1, ["2026-12-16T11:00:00Z"]))

        class Refusing(ledger.LocalStore):
            def put(self, path, data, version, message):
                if path == "notes.json":
                    raise OSError("409")
                return super().put(path, data, version, message)
        self.out.write_text(json.dumps({"at": "2026-12-16T11:30:00Z", "date": "2026-12-16", "asked": [], "error": "timed out"}))
        body, _, error = lr.publish_step("t", "b/r", Refusing(self.st.root), LATER, self.out, "local", "")
        self.assertIn("did not work", body)  # R6: the facts and the notice still go out
        self.assertIn("test_a.py", body)

    def test_a_publish_rerun_hours_later_goes_into_todays_issue(self):
        self.add(*JOBS)
        self.out.write_text(json.dumps({"at": "2026-12-16T23:00:00Z", "date": "2026-12-16", "unchanged": True}))
        with mock.patch.object(lr, "publish_shadow") as publish, mock.patch("monitor_ci.find_daily_issue", return_value=None), \
                mock.patch.object(lr, "report_day", return_value=("2026-12-17", None)):
            lr.publish_step("t", "b/r", self.st, datetime(2026, 12, 17, 0, 30, tzinfo=timezone.utc), self.out, "shadow", "")
            self.assertEqual(publish.call_args[0][2], "2026-12-16")  # it follows its notes step
            lr.publish_step("t", "b/r", self.st, datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc), self.out, "shadow", "")
            self.assertEqual(publish.call_args[0][2], "2026-12-17")

    def test_failed_runs_ask_fewer_problems_that_day_and_their_batch_last(self):
        self.add(*[job(i, [(f"test/registered/m/test_{i}.py", "test_x", f"KeyError: '{i}'")], run=i,
                       when=f"2026-12-16T0{i}:00:00Z") for i in range(1, 9)])
        timed_out = "```json daily-notes\n{}\n```\n\n---\n*Note: agent timed out after 2400s; showing"
        with mock.patch.object(lr, "NOTES_PROBLEMS_PER_RUN", 4):
            with mock.patch("utils.claude_code_analyze", return_value=timed_out), mock.patch("utils.ensure_sglang_repo"):
                self.assertEqual(lr.notes_step("t", "b/r", self.st, NOW, self.out), 1)  # a draft saved from a timeout is no answer
            first = set(json.loads(self.out.read_text())["asked"])
            with mock.patch.object(lr, "publish_shadow", side_effect=RuntimeError("422")):
                with self.assertRaises(RuntimeError):
                    lr.publish_step("t", "b/r", self.st, NOW, self.out, "shadow", "")
            _, _, error = lr.publish_step("t", "b/r", self.st, NOW, self.out, "local", "")  # its publish re-run
            self.assertIn("timed out", error)
            self.assertEqual(self.st.get("notes.json")[0]["failures"]["count"], 1)  # counted once, before publishing
            second = self.run_at(LATER)
            self.assertEqual(len(second), 2)
            self.assertFalse(second & first)  # the failed batch waits
            self.assertEqual(len(self.run_at(LATER + timedelta(hours=1))), 2)  # still that day


def _both(compare, paths):
    from contextlib import ExitStack
    stack = ExitStack()
    stack.enter_context(mock.patch("utils.gh_get", compare))
    stack.enter_context(mock.patch("requests.get", paths))
    return stack


class TestNotesBatches(unittest.TestCase):
    """More problems waiting than one agent's share: up to NOTES_PARALLEL agents at once, a batch each."""
    add, rid = TestNotesBudget.add, TestNotesBudget.rid

    def setUp(self):
        TestNotesBudget.setUp(self)
        for p in (mock.patch.object(lr, "NOTES_PARALLEL", 3), mock.patch.object(lr, "NOTES_PROBLEMS_PER_RUN", 2),
                  mock.patch("utils.create_agent_worktree", side_effect=lambda tag, source=None: Path(f"wt-{tag}"))):
            p.start()
            self.addCleanup(p.stop)

        def evidence(vs, asked, runs, token, paths=None, parts=None):  # one part per problem asked
            parts.update({i: [f"## {i} (new)", "quote"] for i in sorted(asked)})
            return "", set()
        lr.evidence_context.side_effect = evidence

    def tick(self, when, answer):
        """One tick: {batch index: (the IDs its agent was asked about, its evidence)}, and the summary.
        *answer*(batch index, asked IDs) is its raw notes, or an exception it raises."""
        calls = {}

        def agent(context, *a, work_dir=None, **kw):
            k = 0 if work_dir is None or work_dir == Path("wt") else int(str(work_dir).rsplit("-", 1)[1])
            asked = set(re.findall(r"^## (R\d+) .*notes asked this run", context["problems.md"], re.M))
            calls[k] = (asked, set(re.findall(r"^## (R\d+) ", context["evidence.md"], re.M)))
            out = answer(k, asked)
            if isinstance(out, Exception):
                raise out
            return out
        with mock.patch.object(lr, "run_notes_agent", side_effect=agent):
            lr.notes_step("t", "b/r", self.st, when, self.out)
            body, _, _ = lr.publish_step("t", "b/r", self.st, when, self.out, "local", "")
        return calls, body

    def every(self, n):
        self.add(*[job(i, [(f"test/registered/m/test_{i}.py", "test_x", f"KeyError: '{i}'")], run=i) for i in range(1, n + 1)])
        return {self.rid(f"test_{i}.py") for i in range(1, n + 1)}

    def test_more_waiting_problems_are_split_among_agents_at_once(self):
        ids = self.every(7)
        # Each agent writes a note for every problem it sees: only its own batch's are kept.
        calls, _ = self.tick(NOW, lambda k, asked: {"day": {"ask": [f"batch {k}"]}, "problems": {i: {"title": f"from {k}"} for i in ids}})
        self.assertEqual(sorted(len(a) for a, _ in calls.values()), [2, 2, 2])  # 3 agents of 2; the 7th waits
        self.assertFalse(set.intersection(*(a for a, _ in calls.values())))
        self.assertTrue(all(a == e for a, e in calls.values()))  # each agent the evidence of its own problems
        self.assertEqual(lr.evidence_context.call_count, 1)  # each log read once, for all of them
        notes = self.st.get("notes.json")[0]
        for k, (asked, _) in calls.items():
            for i in asked:
                self.assertEqual(notes["problems"][i]["title"], f"from {k}")
        self.assertEqual(notes["day"]["ask"], ["batch 0"])  # the first batch writes the day's notes

    def test_a_batch_whose_agent_failed_is_asked_again_and_the_others_kept(self):
        self.every(4)
        calls, body = self.tick(NOW, lambda k, asked: RuntimeError("timed out") if k == 1 else {"day": {}, "problems": {i: {"title": "t"} for i in asked}})
        record = json.loads(self.out.read_text())
        failed = calls[1][0]
        self.assertEqual(set(record["failed"]), failed)
        self.assertIn("RuntimeError: timed out", record["error"])
        notes = self.st.get("notes.json")[0]
        self.assertEqual(set(notes["problems"]), calls[0][0])  # the other batch's notes kept
        self.assertEqual((notes["failures"]["ids"], notes["failures"]["count"]), (sorted(failed), 1))  # counted; it goes last next time
        self.assertIn("keep the notes of their last good run", body)
        body, _, _ = lr.publish_step("t", "b/r", self.st, NOW, self.out, "local", "")  # its publish run again
        self.assertIn("keep the notes of their last good run", body)
        again, _ = self.tick(LATER, lambda k, asked: {"day": {}, "problems": {i: {"title": "t"} for i in asked}})
        self.assertEqual(set().union(*(a for a, _ in again.values())), failed)  # asked again, alone

    def test_notes_of_the_wrong_shape_fail_and_the_day_comes_from_the_first_that_wrote_one(self):
        self.every(6)
        answers = {0: {"problems": [{"id": "R1"}]},  # not an object by ID
                   1: {"problems": {}}, 2: {"day": {"ask": ["from 2"]}, "problems": {}}}
        calls, _ = self.tick(NOW, lambda k, asked: answers[k])
        record = json.loads(self.out.read_text())
        self.assertEqual(set(record["failed"]), calls[0][0])
        self.assertIn("neither a problems object nor a day object", record["error"])
        self.assertEqual(self.st.get("notes.json")[0]["day"]["ask"], ["from 2"])

    def test_each_agent_regroups_its_own_batch_and_a_worktree_left_behind_keeps_the_notes(self):
        ids = self.every(6)

        def answer(k, asked):  # its own two into one, and into each problem not its own
            mine = sorted(asked)
            return {"problems": {i: {"title": "t"} for i in asked},
                    "split": [{"from": i, "files": ["test_x.py"], "why": "w"} for i in ids - asked] + [{"from": [mine[0]], "files": ["x.py"]}],
                    "regroup": [{"into": mine[0], "from": mine[1:], "why": "w"}] + [{"into": i, "from": [mine[1]], "why": "w"} for i in ids - asked]}
        with mock.patch("utils.remove_agent_worktree", side_effect=subprocess.TimeoutExpired("git", 30)):
            calls, _ = self.tick(NOW, answer)
        record = json.loads(self.out.read_text())
        self.assertNotIn("error", record)  # the cleanup failed, the notes stand
        self.assertEqual(sorted(g["into"] for g in record["raw"]["regroup"]), sorted(min(a) for a, _ in calls.values()))
        self.assertEqual(record["raw"]["split"], [])  # other batches' problems; a list where an ID goes

    def test_regroups_of_two_agents_that_meet_in_an_id_no_agent_has_are_dropped(self):
        regroups = [(0, {"into": "R1", "from": ["R2"]}), (0, {"into": "R9", "from": ["R1"]}), (1, {"into": "R9", "from": ["R5"]}),
                    (2, {"into": "R7", "from": ["R8"]}), (2, {"into": "R6", "from": ["R7"]})]
        self.assertEqual(lr._one_agents(regroups), [{"into": "R7", "from": ["R8"]}, {"into": "R6", "from": ["R7"]}])

    def test_an_agent_whose_notes_cannot_be_used_fails_alone(self):
        self.every(8)
        answers = {0: {"problems": {}, "day": {"ask": []}},  # a day with nothing in it does not hold the place
                   1: {"problems": {}, "day": {"ask": ["from 1"]}},
                   2: {"day": {"status": "RED"}, "problems": [{"id": "R1"}]},  # problems not an object by ID
                   3: {"problems": {}}}
        with mock.patch.object(lr, "NOTES_PARALLEL", 4):
            calls, _ = self.tick(NOW, lambda k, asked: answers[k] if k != 3 else {"problems": {i: {"title": "\ud83d", "fix": "#123\u00b2"} for i in asked}})
        record = json.loads(self.out.read_text())
        self.assertEqual(set(record["failed"]), calls[2][0])  # the bad fix only drops that fix; the surrogate is written
        self.assertIn("neither a problems object nor a day object", record["error"])
        notes = self.st.get("notes.json")[0]
        self.assertEqual(notes["day"]["ask"], ["from 1"])
        self.assertTrue(set(notes["problems"]) >= calls[3][0])

    def test_a_failure_counted_when_its_first_write_fails(self):
        self.every(4)
        put = self.st.put
        failed_once = []

        def flaky(path, data, version, message):
            if message == "ledger: summary notes failed" and not failed_once:
                failed_once.append(1)
                raise OSError("502")
            return put(path, data, version, message)
        with mock.patch.object(self.st, "put", side_effect=flaky):
            self.tick(NOW, lambda k, asked: RuntimeError("timed out") if k == 1 else {"day": {}, "problems": {i: {"title": "t"} for i in asked}})
        self.assertEqual(self.st.get("notes.json")[0]["failures"]["count"], 1)  # kept by the notes' own write


class TestEvidence(unittest.TestCase):
    LOG = "\n".join(["Begin (0/1):", "python3 /sglang-checkout/test/registered/a/test_a.py", "early noise", *["x"] * 6,
                     "Traceback (most recent call last):",
                     '  File "/sglang-checkout/python/sglang/srt/pool.py", line 9, in get',
                     "AttributeError: no 'accept_lens_pool'", "End (0/1):"])

    RUNS = {1: {"id": 1, "workflow": "pr-test-amd.yml", "created_at": "2026-12-16T02:00:00Z", "url": "u1", "head_sha": SHA},
            5: {"id": 5, "workflow": "pr-test-amd.yml", "created_at": "2026-12-15T14:00:00Z", "url": "u5", "head_sha": "b" * 40,
                "status": "completed", "conclusion": "success", "jobs": {"passed": 40, "total": 40}},
            6: {"id": 6, "workflow": "pr-test-amd.yml", "created_at": "2026-12-15T20:00:00Z", "url": "u6", "head_sha": "e" * 40,
                "status": "completed", "conclusion": "cancelled", "jobs": {"passed": 0, "total": 40}}}

    @staticmethod
    def commit(sha, message, date="2026-12-15T20:00:00Z"):
        return {"sha": sha, "html_url": "https://github.com/sgl-project/sglang/commit/" + sha,
                "commit": {"message": message, "committer": {"date": date}}}

    def api(self, compare, by_path, compare_status=200, log=None, log_status=200):
        """GitHub as the evidence reads it, through ``requests.get``: the job logs, the compare API
        and the commits by path."""
        log = self.LOG if log is None else log

        def get(url, headers=None, params=None, **kw):
            if url.endswith("/logs"):
                return mock.Mock(status_code=log_status, text=log)
            if "/compare/" in url:
                return mock.Mock(status_code=compare_status, json=lambda: {"commits": compare, "total_commits": len(compare)})
            return mock.Mock(status_code=200, json=lambda: by_path)
        self.get = mock.Mock(side_effect=get)
        return mock.patch("requests.get", self.get)

    def calls(self, part):
        return [c for c in self.get.call_args_list if part in c.args[0]]

    def test_the_evidence_quotes_the_log_and_the_commits_between_the_two_runs(self):
        state = ledger_state(JOBS)
        vs = lr.views(state, BY_ID, NOW)
        a = group_of(state, "test_a.py")
        inside, outside = self.commit("c" * 40, "Rename the pool (#58344)\n\nbody"), self.commit("d" * 40, "Older (#1)")
        traced = {}
        with self.api([inside], [inside, outside]):
            text, unread = lr.evidence_context(vs, {a}, self.RUNS, "t", traced)
        self.assertEqual(traced, {k: ["python/sglang/srt/pool.py"] for k in next(v for v in vs if v["id"] == a)["incident_keys"]})
        self.assertIn("AttributeError: no 'accept_lens_pool'", text)
        self.assertNotIn("early noise", text)
        self.assertIn("The run before it on main", text)
        self.assertIn("Rename the pool (#58344)", text)
        self.assertNotIn("Older (#1)", text)  # touched the file, but not between the two runs
        self.assertIn(f"compare/{'b' * 40}...{SHA}", self.calls("/compare/")[0].args[0])  # the run before: not the cancelled one
        paths = [c.kwargs["params"]["path"] for c in self.calls("/commits")]
        self.assertEqual(paths[:2], ["python/sglang/srt/pool.py", "test/registered/a/test_a.py"])  # the traceback's first
        self.assertNotIn(group_of(state, "test_b.py"), text)  # only the problems asked

    def test_the_run_before_is_one_that_ran_the_failing_job(self):
        state = ledger_state(JOBS)
        vs = lr.views(state, BY_ID, NOW)
        a = group_of(state, "test_a.py")
        c = self.commit("c" * 40, "x")
        skipped = {**self.RUNS, 7: {**self.RUNS[5], "id": 7, "created_at": "2026-12-15T22:00:00Z", "head_sha": "f" * 40,
                                    "passed": ["other (rocm10)"], "failed": []}}
        with self.api([c], [c]):
            lr.evidence_context(vs, {a}, skipped, "t")
        self.assertIn(f"compare/{'b' * 40}...{SHA}", self.calls("/compare/")[0].args[0])  # not the run that skipped it
        ran = {**skipped, 7: {**skipped[7], "passed": [JOBS[0]["name"].replace(", 3)", ", 5)")]}}  # its suite, another partition
        with self.api([c], [c]):
            lr.evidence_context(vs, {a}, ran, "t")
        self.assertIn(f"compare/{'f' * 40}...{SHA}", self.calls("/compare/")[0].args[0])
        # The first failing run's other failing job counts too, whichever of the two ended first.
        two = [JOBS[0], {**JOBS[0], "job_id": 9, "name": "stage-c-other (rocm10, linux-mi300-1gpu-sglang)"}]
        state = ledger_state(two)
        a = group_of(state, "test_a.py")
        other = {**skipped, 7: {**skipped[7], "passed": ["stage-c-other (rocm10, linux-mi300-1gpu-sglang)"]}}
        for order in (two, two[::-1]):
            with self.api([c], [c]):
                lr.evidence_context(lr.views(state, {j["job_id"]: j for j in order}, NOW), {a}, other, "t")
            self.assertIn(f"compare/{'f' * 40}...{SHA}", self.calls("/compare/")[0].args[0])

    def test_each_log_is_read_once_and_what_could_not_be_read_says_so(self):
        jobs = [job(1, [("test/registered/a/test_a.py", "TestA.test_x", "AttributeError: no 'accept_lens_pool'"),
                        ("test/registered/c/test_c.py", "test_z", "KeyError: 'k'")])]
        state = ledger_state(jobs)
        vs = lr.views(state, {1: jobs[0]}, NOW)
        ids = {v["id"] for v in vs}
        self.assertEqual(len(ids), 2)
        with self.api([self.commit("c" * 40, "")], [self.commit("c" * 40, "")], compare_status=403):
            text, unread = lr.evidence_context(vs, ids, self.RUNS, "t")
        self.assertEqual(len(self.calls("/logs")), 1)  # two problems, one job
        self.assertIn("could not be read (HTTP 403)", text)
        self.assertIn("the log does not show this failure", text)  # test_c.py has no attempt in this log
        traced = {}
        with mock.patch.object(lr, "EVIDENCE_SECS", 0), self.api([], []):
            text, unread = lr.evidence_context(vs, ids, self.RUNS, "t", traced)
        self.assertEqual(traced, {})  # nothing to tell a fix by
        self.assertEqual(self.calls("/logs"), [])
        self.assertIn("not read: the evidence time ran out", text)
        self.assertEqual(unread, ids)  # no log read: not covered unless the agent writes about them
        with self.api([], [], log_status=403):
            _, unread = lr.evidence_context(vs, ids, self.RUNS, "t")
        self.assertEqual(unread, ids)

        # A job with no log of its own (GitHub no longer has it, or its runner was lost): said so, not left unread.
        gone = {**jobs[0], "log": "gone", "error": {"kind": "step-failed", "steps": ["Run test"]}}
        with self.api([], []):
            text, unread = lr.evidence_context(lr.views(state, {1: gone}, NOW), ids, self.RUNS, "t")
        self.assertEqual((self.calls("/logs"), unread), ([], set()))
        self.assertIn("[no log: GitHub no longer has it; it ended step-failed in `Run test`]", text)
        never = {**jobs[0], "runner": None, "error": {"kind": "cancelled", "steps": []}}  # cancelled while queued
        with self.api([], []):
            text, _ = lr.evidence_context(lr.views(state, {1: never}, NOW), ids, self.RUNS, "t")
        self.assertEqual(self.calls("/logs"), [])
        self.assertIn("[no log: it never got a runner; it ended cancelled]", text)
        # The newest job with a log is quoted rather than a newer one without, and a log that
        # could not be read leaves the problem unread whatever job had none.
        older = {**jobs[0], "job_id": 2, "completed_at": "2026-12-16T02:00:00Z"}
        both = {1: gone, 2: older}
        vs2 = lr.views(ledger_state([gone, older]), both, NOW)
        with self.api([], []):
            lr.evidence_context(vs2, {v["id"] for v in vs2}, self.RUNS, "t")
        self.assertEqual([c.args[0].split("/jobs/")[1] for c in self.calls("/logs")], ["2/logs"])
        with self.api([], [], log_status=503):
            _, unread = lr.evidence_context(vs2, {v["id"] for v in vs2}, self.RUNS, "t")
        self.assertEqual(unread, {v["id"] for v in vs2})
        # A job with no log in one workflow, and one whose log could not be read in another: unread.
        other = {**jobs[0], "job_id": 3, "run_id": 3, "workflow": "nightly-test-amd.yml"}
        vs3 = lr.views(ledger_state([gone, other]), {1: gone, 3: other}, NOW)
        with self.api([], [], log_status=503):
            _, unread = lr.evidence_context(vs3, {v["id"] for v in vs3}, self.RUNS, "t")
        self.assertEqual(unread, {v["id"] for v in vs3})
        never = {**never, "failures": []}  # a job-level failure: whether a test ran is not known
        body, _, _ = lr.render(ledger_state([never]), {1: never}, {}, {}, NOW, "2026-12-16")
        self.assertEqual(body.count("no log: tests unknown"), 2)  # its section's row and the drill-down
        earlier = {**never, "job_id": 4, "run_id": 4, **{k: "2026-12-13T03:00:00Z" for k in ("completed_at", "started_at", "run_created_at")}}
        body, _, _ = lr.render(ledger_state([earlier, never]), {1: never, 4: earlier}, {}, {}, NOW, "2026-12-16")
        self.assertIn("no log: tests unknown", next(line for line in body.splitlines() if line.startswith("| <!-- R")))  # continuing

    def test_a_big_log_gives_the_files_own_attempt(self):
        raw = "\n".join(["Begin (0/2):", "Traceback (most recent call last):", "RuntimeError: a broke", "End (0/2):",
                         "filename='/root/miles/tests/e2e/test_a.py', elapsed=10", "Begin (1/2):", "x" * 400,
                         "Traceback (most recent call last):", "RuntimeError: b broke", "End (1/2):",
                         "filename='/root/miles/tests/e2e/test_b.py', elapsed=10"])
        with mock.patch.object(lr, "EVIDENCE_LOG_CHARS", 300):
            part = lr._log_part(raw, "tests/e2e/test_a.py")
        self.assertIn("a broke", part)
        self.assertNotIn("b broke", part)

    def test_frames_cut_from_the_quote_still_count_and_an_old_pr_test_is_a_pr_test(self):
        state = ledger_state(JOBS)
        vs = lr.views(state, BY_ID, NOW)
        a = group_of(state, "test_a.py")
        frames = [f'  File "/sglang-checkout/python/sglang/srt/m{i}.py", line 1, in f' for i in range(80)]
        log = "\n".join(["Begin (0/1):", "python3 /sglang-checkout/test/registered/a/test_a.py",
                         "Traceback (most recent call last):", *frames, "AttributeError: no 'accept_lens_pool'", "End (0/1):"])
        old = {**BY_ID[1], "event": "pull_request"}
        del old["pr"]
        with self.api([], [], log=log):
            text, _ = lr.evidence_context(lr.views(state, {**BY_ID, 1: old}, NOW), {a}, self.RUNS, "t")
        self.assertIn("PR test, PR not known", text)
        self.assertIn("No commit window: PR tests only", text)
        with self.api([], [], log=log):
            lr.evidence_context(vs, {a}, self.RUNS, "t")
        self.assertIn("python/sglang/srt/m79.py", [c.kwargs["params"]["path"] for c in self.calls("/commits")])

    def test_a_big_log_s_attempt_is_found_by_its_begin_not_the_timings_table(self):
        raw = "\n".join(["Begin (0/2):", "python3 /sglang-checkout/test/registered/a/test_e.py", "RuntimeError: e broke",
                         "End (0/2):", "Begin (1/2):", "python3 /sglang-checkout/test/registered/a/test_d.py", "x" * 400,
                         "RuntimeError: d broke", "End (1/2):", "Test Summary: 0/2 passed",
                         '{"file": "/sglang-checkout/test/registered/a/test_e.py", "passed": false}'])
        with mock.patch.object(lr, "EVIDENCE_LOG_CHARS", 300):
            part = lr._log_part(raw, "test/registered/a/test_e.py")
        self.assertIn("e broke", part)
        self.assertNotIn("d broke", part)

    def test_no_window_for_the_image_s_code_or_miles_and_a_pr_failure_does_not_hide_main_s(self):
        baked = job(9, [("test/test_contract.py", "test_reads", "KeyError: 'k'")], run=9,
                    workflow="sgl-project/sgl-amd-mono/nightly-amd.yml")
        baked["failures"][0]["context"] = "image-baked-mono-unit-tests"
        (v,) = lr.views(ledger_state([baked]), {9: baked}, NOW)
        self.assertIn("image", lr._window(v, self.RUNS)[2])
        own = job(10, [("tests/test_m.py", "test_m", "KeyError: 'm'")], run=10, workflow="radixark/miles/pr-test-rocm.yml")
        (v,) = lr.views(ledger_state([own]), {10: own}, NOW)
        self.assertIsNotNone(lr._window(v, self.RUNS)[0])  # Miles' own tests test the run's commit
        pr = job(11, [("test/registered/a/test_a.py", "TestA.test_x", "AttributeError: no 'accept_lens_pool'")], run=11,
                 when="2026-12-15T13:00:00Z", pr=266)
        state = ledger_state([JOBS[0], pr])
        state["problems"] = {pid: {**p, "group": "R1"} for pid, p in state["problems"].items()}
        (v,) = [v for v in lr.views(state, {1: JOBS[0], 11: pr}, NOW) if v["id"] == "R1"]
        first, before, why = lr._window(v, self.RUNS)
        self.assertEqual((first["job"]["job_id"], before["id"]), (1, 5), why)

    def test_a_problem_none_of_whose_logs_were_read_stays_uncovered(self):
        state = ledger_state(JOBS)
        a = group_of(state, "test_a.py")
        record = {"at": "2026-12-16T10:40:00Z", "inputs": ["2026-12-16", f"{a}:1"], "unread": [a],
                  "shapes": {v["id"]: sorted(v["incident_keys"]) for v in lr.views(state, BY_ID, NOW)}}
        inputs, _, _ = lr.coverage(state, BY_ID, record, set(), NOW)
        self.assertNotIn(f"{a}:1", inputs)
        inputs, _, _ = lr.coverage(state, BY_ID, {**record, "jobs": [1]}, {a}, NOW)  # unless the agent wrote about it
        self.assertIn(f"{a}:1", inputs)

    def test_traceback_paths_as_pytest_prints_them(self):
        text = "\n".join(["../python/sglang/srt/managers/scheduler.py:120: in run", "    x()",
                          "../python/sglang/srt/mem_cache/pool.py:88: AttributeError",
                          '  File "/usr/lib/python3.12/site-packages/torch/x.py", line 3, in f'])
        self.assertEqual(lr._traceback_files(text), ["python/sglang/srt/mem_cache/pool.py", "python/sglang/srt/managers/scheduler.py"])

    def test_the_window_is_main_s_first_failing_run_by_creation(self):
        late = job(7, [("test/registered/a/test_a.py", "TestA.test_x", "AttributeError: no 'accept_lens_pool'")], run=7,
                   when="2026-12-16T04:00:00Z", run_at="2026-12-16T01:00:00Z")
        pr = job(8, [("test/registered/a/test_a.py", "TestA.test_x", "AttributeError: no 'accept_lens_pool'")], run=8,
                 when="2026-12-16T00:30:00Z", pr=266)
        jobs = [JOBS[0], late, pr]
        state = ledger_state(jobs)
        v = next(v for v in lr.views(state, {j["job_id"]: j for j in jobs}, NOW) if "test/registered/a/test_a.py" in v["files"])
        first, before, _ = lr._window(v, self.RUNS)
        self.assertEqual(first["job"]["job_id"], 7)  # created first, though it finished later; the PR test is not main's
        self.assertEqual(before["id"], 5)
        miles = job(9, [("tests/e2e/test_m.py", "", "exit code 1")], run=9, workflow="nightly-test-amd-miles-rocm10.yml")
        state = ledger_state([miles])
        (v,) = lr.views(state, {9: miles}, NOW)
        self.assertEqual(lr._window(v, self.RUNS)[:2], (None, None))

    def test_the_agent_gets_the_evidence_and_the_analyses_only_in_a_comparison(self):
        with tempfile.TemporaryDirectory() as d:
            st = TestSteps.store(self, d)
            for analyses in (False, True):
                with mock.patch.multiple(lr, report_day=mock.Mock(return_value=("2026-12-16", 5)), _shadow_issue=mock.Mock(return_value=None),
                                         evidence_context=mock.Mock(return_value=("E", set()))), \
                        mock.patch("utils.get_issue", return_value={"body": ""}), \
                        mock.patch("daily_cross_workflow_summary.collect_workflow_analyses", return_value={}) as collect, \
                        mock.patch.object(lr, "run_notes_agent", return_value={"day": {}}) as agent:
                    lr.notes_step("t", "b/r", st, NOW, Path(d) / "out.json", analyses=analyses)
                context = agent.call_args[0][0]
                self.assertEqual(context["evidence.md"], "E")
                self.assertEqual("per-workflow-analyses.md" in context, analyses)
                self.assertEqual(collect.called, analyses)


class TestShadowIssue(unittest.TestCase):
    def test_the_days_shadow_issue_is_found_by_title(self):
        listed = mock.Mock(status_code=200, json=lambda: [{"number": 5, "title": "[CI Ledger] Daily Report (shadow) - 2026-12-16"}])
        with mock.patch("utils.gh_get", return_value=listed), mock.patch("utils.update_issue_body") as update, \
                mock.patch("utils.create_github_issue") as create:
            self.assertEqual(lr.publish_shadow("t", "b/r", "2026-12-16", "body"), 5)
            update.assert_called_once_with("t", "b/r", 5, "body")
            create.assert_not_called()
            listed.json = lambda: []
            create.return_value = {"number": 6}
            self.assertEqual(lr.publish_shadow("t", "b/r", "2026-12-16", "body"), 6)
            # Created with a short body (GitHub refuses a long one there), then edited.
            self.assertNotEqual(create.call_args[0][2], "body")
            update.assert_called_with("t", "b/r", 6, "body")


class TestAutofixReadsIt(unittest.TestCase):
    def test_own_tests_finds_each_problems_files(self):
        state = ledger_state(JOBS)
        body, _, _ = lr.render(state, BY_ID, {}, {}, NOW, "2026-12-16")
        sections = problem_sections(body)
        rid = group_of(state, "test_a.py")
        tests = own_tests([{"job_id": 1, "workflow": "pr-test-amd.yml", "job_name": "x", "analysis":
                            "### Failed Tests\n| Test File | Test Function | Error |\n|---|---|---|\n"
                            "| `test/registered/a/test_a.py` | `TestA.test_x` | e |\n"}],
                          "\n".join(sections[rid]["text"]), exclusive=False)
        self.assertEqual(tests, [("test/registered/a/test_a.py", "TestA.test_x")])


if __name__ == "__main__":
    unittest.main()
