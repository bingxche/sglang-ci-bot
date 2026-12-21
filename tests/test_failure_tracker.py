import base64
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import failure_tracker as ft  # noqa: E402
import utils  # noqa: E402

WF = "pr-test-amd.yml"
CFG = ft.TRACKED_WORKFLOWS[WF]
SNAPSHOT = "2026-11-12 07:26 UTC"
TODAY = "2026-11-12"
DAILY = "https://github.com/bingxche/sglang-ci-bot/issues/287"


def _entry(name, first, last, error="AssertionError", **extra):
    e = {
        "test_file": f"test/{name}.py", "test_function": "test_x",
        "cluster": "", "error": error, "job_url": "", "job_name": "", "job_id": None,
        "detail_url": "", "first_seen": first, "last_seen": last, "fail_runs": ["1"],
        "observed": 1, "streak": 1,
    }
    e.update(extra)
    return e


def _state(*entries, archive=()):
    state = ft.upgrade_state({"version": ft.STATE_VERSION, "active": {}, "archive": []})
    for e in entries:
        state["active"][f"{e['test_file']}::{e['test_function']}"] = e
    state["archive"] = [list(a) for a in archive]
    return state


def _row(tf, fn, run="100", **extra):
    url = f"https://github.com/sgl-project/sglang/actions/runs/{run}/job/9{run}"
    return {"workflow": WF, "test_file": tf, "test_function": fn, "error": "boom",
            "job_url": url, "job_id": int(f"9{run}"), **extra}


def _resp(payload):
    r = MagicMock()
    r.json.return_value = payload
    r.raise_for_status.return_value = None
    return r


def _analysis(run, job, table_rows):
    rows = "\n".join(f"| `{tf}` | `{fn}` | err | x |" for tf, fn in table_rows)
    return {
        "job_id": job, "job_name": f"job-{job}",
        "run_url": f"https://github.com/sgl-project/sglang/actions/runs/{run}",
        "analysis": f"### Failed Tests\n| Test File | Test Function | Error | Note |\n|---|---|---|---|\n{rows}\n",
    }


class CanonicalTestTest(unittest.TestCase):
    def test_variants_of_one_test_share_a_key(self):
        # Seen in sgl-project/sglang#45847: one failure, several rows.
        variants = [
            ("`t/a.py`", "TestA::test_b[x]"),
            ("./t/a.py", "TestA.test_b[x]"),
            ("t/a.py", "`TestA.test_b[x]` (most likely; rank 0 did not name it)"),
        ]
        self.assertEqual({ft.canonical_test(*v) for v in variants}, {("t/a.py", "TestA.test_b[x]")})

    def test_placeholders_name_no_function(self):
        for fn in ("N/A", "N/A (module import)", "unknown (likely test_x[17])",
                   "unidentified (likely x)", "—", ""):
            self.assertEqual(ft.canonical_test("t/a.py", fn), ("t/a.py", ""), fn)
        self.assertEqual(ft.canonical_test("t/a.py", "none_left")[1], "none_left")

    def test_step_descriptors_share_one_form(self):
        # Every one of these named the same timeout on #45847 on 2026-11-13.
        for desc in (
            "step: Run diffusion unit tests (multimodal-gen-test-1-gpu-amd)",
            "step timeout: Run diffusion unit tests",
            "step 'Run diffusion unit tests' timeout",
            "step Run diffusion unit tests timed out",
            "(step-level) Run diffusion unit tests, run_suite.py --suite unit --partition-id 3",
            "step: Run diffusion unit tests (not a test)",
        ):
            self.assertEqual(ft.canonical_test(desc, "N/A"), ("step: Run diffusion unit tests", ""), desc)
        self.assertEqual(
            ft.canonical_test("N/A: pre-flight step Ensure VRAM is clear (scripts/ci/amd/x.sh rocm)", ""),
            ("step: Ensure VRAM is clear", ""))

    def test_lost_runner_keeps_its_step_but_not_its_job(self):
        self.assertEqual(
            ft.canonical_test("runner lost during Run diffusion server tests (1-GPU) "
                              "(multimodal-gen-test-1-gpu-amd (rocm724, 2))", ""),
            ("runner lost during Run diffusion server tests (1-GPU)", ""))

    def test_a_real_test_file_is_left_alone(self):
        self.assertEqual(ft.canonical_test("test/registered/amd/test_x.py", "test_y"),
                         ("test/registered/amd/test_x.py", "test_y"))


class SplitTestsTest(unittest.TestCase):
    def test_one_cell_naming_several_tests(self):
        self.assertEqual(
            [fn for _, fn in ft.split_tests(
                "t/v.py", "test_a, test_b[x / y], test_c[1], [2], 10 tests, subtest q='z'")],
            ["test_a", "test_b[x]", "test_b[y]", "test_c[1]", "test_c[2]"])

    def test_notes_after_a_colon_and_star_variants(self):
        self.assertEqual(ft.split_tests("t/a.py", "TestA.test_b: subtests A and B"),
                         [("t/a.py", "TestA.test_b")])
        self.assertEqual(ft.split_tests("t/a.py", "test_b[*]"), [("t/a.py", "test_b")])

    def test_commas_inside_brackets_stay(self):
        self.assertEqual(ft.split_tests("t/a.py", "test_x[a, b]"), [("t/a.py", "test_x[a, b]")])


class UpgradeStateTest(unittest.TestCase):
    def test_version_2_drops_ids_and_days_and_needs_backfill(self):
        v2 = {
            "version": 2, "next_id": 3,
            "active": {
                "t/a.py::TestA::test_b": {"id": "A1", "test_file": "t/a.py", "test_function": "TestA::test_b",
                                          "first_seen": "2026-10-22", "last_seen": "2026-10-23",
                                          "seen_days": 2, "streak_start": "2026-10-22"},
                "t/a.py::TestA.test_b": {"id": "A2", "test_file": "t/a.py", "test_function": "TestA.test_b",
                                         "first_seen": "2026-10-24", "last_seen": "2026-10-25",
                                         "error": "newer", "seen_days": 2},
            },
            "archive": [["A9", "t/z.py::f[*]", "2026-09-01", "2026-09-02", 2, "old"]],
        }
        state = ft.upgrade_state(v2)
        self.assertEqual(list(state["active"]), ["t/a.py::TestA.test_b"])
        merged = state["active"]["t/a.py::TestA.test_b"]
        self.assertEqual((merged["first_seen"], merged["last_seen"], merged["error"]),
                         ("2026-10-22", "2026-10-25", "newer"))
        self.assertFalse({"id", "seen_days", "streak_start"} & set(merged))
        self.assertEqual(state["archive"], [["t/z.py::f", "2026-09-01", "2026-09-02", 0, 0, "old"]])
        self.assertTrue(ft.needs_backfill(state))

    def test_no_agent_holds_the_ledgers_token(self):
        with patch.dict("os.environ", {"LEDGER_TOKEN": "ghs_x", "PATH": "/bin"}):
            self.assertNotIn("LEDGER_TOKEN", utils.env_without_tokens())
        self.assertIn("LEDGER_TOKEN", utils._SECRET_ENV)
        seen = []  # nor the tracker's own agent, which keeps a GitHub token

        def fake_run(cmd, **kwargs):
            seen.append(kwargs["env"])
            return subprocess.CompletedProcess(cmd, 0, stdout="rows", stderr="")

        env = {"ANTHROPIC_BASE_URL": "https://gw", "ANTHROPIC_DEFAULT_SONNET_MODEL": "S",
               "AGENT_MODEL_FAILURE_TRACKER_DATA": "sonnet", "GH_PAT": "ghp_x", "LEDGER_TOKEN": "ghs_x"}
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", env, clear=True), \
                patch.object(utils.subprocess, "run", side_effect=fake_run):
            utils.claude_code_analyze("Task: Failure Tracker Data\nDate: x", work_dir=Path(tmp))
        self.assertTrue(seen and all("LEDGER_TOKEN" not in e and e.get("GH_PAT") for e in seen))

    def test_the_ledger_as_its_source_is_kept(self):
        body = f"{ft.STATE_PREFIX}\n{json.dumps({**_state(), 'source': 'ledger', 'exact': True})}\n{ft.STATE_SUFFIX}"
        self.assertEqual((ft.load_state(body).get("source"), ft.load_state(body).get("exact")), ("ledger", True))
        body = f"{ft.STATE_PREFIX}\n{json.dumps({**_state(), 'source': 'other'})}\n{ft.STATE_SUFFIX}"
        self.assertNotIn("source", ft.load_state(body))

    def test_version_1_still_loads(self):
        state = ft.upgrade_state({"t/c.py::N/A": {"test_file": "t/c.py", "test_function": "N/A",
                                                  "first_seen": "2026-10-21", "last_seen": "2026-10-21"}})
        self.assertEqual(list(state["active"]), ["t/c.py::"])

    def test_round_trip_through_the_body(self):
        state = _state(_entry("a", "2026-11-01", TODAY, variants=["rocm10"]),
                       archive=[["t/z.py::", "2026-09-01", "2026-09-02", 2, 5, "e"]])
        state["runs"] = {"1": ["2026-11-01T01:10:00Z", "rocm10"]}
        body = ft.render_body(WF, "PR Test (AMD)", state, SNAPSHOT, DAILY)
        self.assertEqual(ft.load_state(body), state)
        self.assertFalse(ft.needs_backfill(ft.load_state(body)))

    def test_comment_closer_in_text_cannot_break_the_blob(self):
        state = _state(_entry("a", TODAY, TODAY, error="x --> y"))
        body = ft.render_body(WF, "PR Test (AMD)", state, SNAPSHOT, DAILY)
        self.assertEqual(ft.load_state(body)["active"], state["active"])


class MergeStateTest(unittest.TestCase):
    def test_runs_are_recorded_once_per_run(self):
        state = _state()
        ft.merge_state(state, [_row("t/a.py", "test_a", run="100")], "2026-11-10", "")
        ft.merge_state(state, [_row("t/a.py", "test_a", run="100")], "2026-11-10", "")  # hourly tick
        ft.merge_state(state, [_row("t/a.py", "test_a", run="101")], "2026-11-11", "")
        e = state["active"]["t/a.py::test_a"]
        self.assertEqual((e["fail_runs"], e["first_seen"], e["last_seen"]),
                         (["100", "101"], "2026-11-10", "2026-11-11"))

    def test_one_row_naming_several_tests_becomes_several_entries(self):
        state = _state()
        ft.merge_state(state, [_row("t/v.py", "test_a, test_b[x / y]")], TODAY, "")
        self.assertEqual(sorted(state["active"]), ["t/v.py::test_a", "t/v.py::test_b[x]", "t/v.py::test_b[y]"])

    def test_fix_pr_is_kept_until_the_analysis_says_none(self):
        state = _state()
        ft.merge_state(state, [_row("t/a.py", "f", fix_pr="[#1](u)")], "2026-11-10", "")
        ft.merge_state(state, [_row("t/a.py", "f")], "2026-11-11", "")
        self.assertEqual(state["active"]["t/a.py::f"]["fix_pr"], "[#1](u)")
        ft.merge_state(state, [_row("t/a.py", "f", fix_pr="")], "2026-11-12", "")
        self.assertEqual(state["active"]["t/a.py::f"]["fix_pr"], "")

    def test_archived_failure_comes_back_with_a_fresh_history(self):
        state = _state(archive=[["t/a.py::f", "2026-08-01", "2026-09-01", 5, 9, "old"]])
        ft.merge_state(state, [_row("t/a.py", "f", run="200")], TODAY, "")
        e = state["active"]["t/a.py::f"]
        self.assertEqual((e["first_seen"], e["back_from"], e["fail_runs"]), (TODAY, "2026-09-01", ["200"]))
        self.assertEqual(state["archive"], [])
        self.assertEqual(ft.classify(e, TODAY), "flaky")

    def test_an_earlier_day_merged_again_adds_only_its_run(self):
        state = _state()
        ft.merge_state(state, [_row("t/a.py", "f", run="101")], "2026-11-12", "https://d/1#job-")
        ft.merge_state(state, [{**_row("t/a.py", "f", run="100"), "error": "older"}], "2026-11-11", "")  # the shadow's
        e = state["active"]["t/a.py::f"]
        self.assertEqual((e["first_seen"], e["last_seen"], e["fail_runs"]), ("2026-11-12", "2026-11-12", ["101", "100"]))
        self.assertEqual((e["error"], e["detail_url"]), ("boom", "https://d/1#job-9101"))  # the newer job's

    def test_an_exact_name_is_one_test(self):
        state = _state()
        ft.merge_state(state, [_row("t/a.py", "test_op[a / b]"), _row("t/a.py", "test_op[FOO::item]")], TODAY, "", exact=True)
        self.assertEqual(sorted(state["active"]), ["t/a.py::test_op[FOO::item]", "t/a.py::test_op[a / b]"])

    def test_the_ledgers_names_stay_as_they_ran_through_the_issue(self):
        state = {**_state(), "source": "ledger", "exact": True}
        rows = [_row(f"{SUITE}: step: Run test", "RuntimeError: worker 3 died", run="100"),
                _row(f"{SUITE}: step: Run test", "RuntimeError: x", run="101"), _row("t/a.py", "test_op[a / b]", run="100")]
        ft.merge_state(state, rows, TODAY, "", exact=True)
        state["archive"] = [[f"{SUITE}: step: Run test::ValueError: y", "2026-09-01", "2026-10-01", 1, 1, "y"]]
        back = ft.load_state(ft.render_body(WF, "x", state, SNAPSHOT, DAILY))
        self.assertEqual((sorted(back["active"]), back["archive"]), (sorted(state["active"]), state["archive"]))
        ft.merge_state(back, rows, TODAY, "", exact=True)  # the next tick finds them
        self.assertEqual(len(back["active"]), 3)
        back.pop("source")  # the analyses write the tracker again: what they read back keeps the names too
        self.assertEqual(sorted(ft.load_state(ft.render_body(WF, "x", back, SNAPSHOT, DAILY))["active"]), sorted(state["active"]))

    def test_a_day_merged_again_from_before_a_comeback_is_the_failure_before(self):
        state = _state(_entry("a", "2026-11-11", TODAY, test_file="t/a.py", test_function="f", fail_runs=["300"],
                              back_from="2026-10-01"))
        ft.merge_state(state, [_row("t/a.py", "f", run="100")], "2026-09-20", "", exact=True)
        self.assertEqual(state["active"]["t/a.py::f"]["fail_runs"], ["300"])
        ft.merge_state(state, [_row("t/a.py", "f", run="101")], "2026-10-05", "", exact=True)  # quiet over 30 days before
        self.assertEqual(state["active"]["t/a.py::f"]["fail_runs"], ["300"])
        ft.merge_state(state, [_row("t/a.py", "f", run="102")], "2026-11-01", "", exact=True)
        self.assertEqual(state["active"]["t/a.py::f"]["fail_runs"], ["300", "102"])

    def test_a_test_the_analyses_named_otherwise_gives_its_history_to_the_ledgers_name(self):
        state = _state(_entry("a", "2026-10-21", "2026-12-16", test_file="multimodal_gen/test/unit/test_a.py", test_function="test_x",
                              fail_runs=["50", "60"], fix_pr="[#42](u)", back_from="2026-09-01"),
                       _entry("b", "2026-10-01", "2026-12-16", test_file="python/sglang/t/test_b.py", test_function="test_y"),
                       _entry("c", "2026-10-05", "2026-11-12", test_file="python/sglang/t/test_c.py", test_function="test_z"),
                       _entry("s", "2026-10-02", "2026-11-12", test_file="step: Run test", test_function=""),
                       _entry("x", "2026-09-01", "2026-11-12", test_file="x/test_a.py", test_function="test_x"),
                       _entry("o", "2026-09-15", "2026-11-12", test_file="t/test_b.py", test_function="test_other"),
                       _entry("n", "2026-10-03", "2026-12-17", test_file="t/test_n.py", test_function="test_n"),
                       _entry("g", "2026-09-03", "2026-10-01", test_file="t/test_g.py", test_function="test_g"),
                       _entry("e", "2026-10-04", "2026-11-20", test_file="t/test_e.py", test_function="test_e", fix_pr="[#8](w)"),
                       _entry("E", "2026-11-25", "2026-12-16", test_file="python/sglang/t/test_e.py", test_function="test_e",
                              fix_pr="[#7](v)"))
        before = set(state["active"])
        ft.merge_state(state, [_row("python/sglang/t/test_n.py", "test_n", run="90")], "2026-12-10", "", exact=True)
        rows = [_row("python/sglang/multimodal_gen/test/unit/test_a.py", "test_x"), _row("python/sglang/t/test_b.py", "test_y[p1]"),
                _row("python/sglang/t/test_b.py", "test_y[p2]"), _row("python/sglang/t/test_c.py", "test_z"),
                _row("python/sglang/t/test_c.py", "test_z[p]"), _row(f"{SUITE}: step: Run test", "RuntimeError: x"),
                _row("python/sglang/t/test_g.py", "test_g"), _row("python/sglang/t/test_e.py", "test_e")]
        ft.merge_state(state, rows, "2026-12-17", "", exact=True)
        named = {f"{r['test_file']}::{r['test_function']}" for r in rows} | {"python/sglang/t/test_n.py::test_n"}
        self.assertEqual(ft.adopt_history(state, before, named), 2)  # test_a's path, and test_e's into a name both had
        a, active = state["active"]["python/sglang/multimodal_gen/test/unit/test_a.py::test_x"], state["active"]
        self.assertEqual((a["first_seen"], a["back_from"], a["last_seen"], set(a["fail_runs"]), a["fix_pr"]),
                         ("2026-10-21", "2026-09-01", "2026-12-17", {"50", "60", "100"}, "[#42](u)"))
        e = active["python/sglang/t/test_e.py::test_e"]
        self.assertEqual((e["first_seen"], e["fix_pr"]), ("2026-10-04", "[#7](v)"))  # the ledger's own fix stays
        self.assertFalse({"multimodal_gen/test/unit/test_a.py::test_x", "t/test_e.py::test_e"} & set(active))
        self.assertEqual({active[f"python/sglang/t/test_b.py::test_y[{p}]"]["first_seen"] for p in ("p1", "p2")}, {"2026-12-17"})
        self.assertEqual(active["python/sglang/t/test_b.py::test_y"]["last_seen"], "2026-12-16")  # each parameter its own failure
        self.assertEqual(active["python/sglang/t/test_c.py::test_z"]["first_seen"], "2026-10-05")  # the same name, merged as it is
        self.assertEqual(active["python/sglang/t/test_c.py::test_z[p]"]["first_seen"], "2026-12-17")  # the ledger names test_z too
        self.assertEqual(active["x/test_a.py::test_x"]["first_seen"], "2026-09-01")  # another directory
        self.assertEqual(active["t/test_b.py::test_other"]["first_seen"], "2026-09-15")  # another test
        self.assertIn("t/test_n.py::test_n", active)  # failed later than the ledger saw it
        self.assertEqual(active["python/sglang/t/test_n.py::test_n"]["first_seen"], "2026-12-10")
        self.assertIn("t/test_g.py::test_g", active)  # quiet as long as an archive takes before the ledger's
        self.assertEqual(active["python/sglang/t/test_g.py::test_g"]["first_seen"], "2026-12-17")
        self.assertEqual(active[f"{SUITE}: step: Run test::RuntimeError: x"]["first_seen"], "2026-12-17")  # no one test
        self.assertIn("step: Run test::", active)
        # A name more than one of the ledger's files ends in is no one test, nor a name that is no test file.
        state = _state(_entry("d", "2026-10-01", "2026-12-16", test_file="test_d.py", test_function="test_w"),
                       _entry("r", "2026-10-01", "2026-12-16", test_file="Run test", test_function=""))
        rows = [_row("python/sglang/a/test_d.py", "test_w"), _row("test/registered/b/test_d.py", "test_w"), _row("x/Run test", "")]
        before = set(state["active"])
        ft.merge_state(state, rows, "2026-12-17", "", exact=True)
        self.assertEqual(ft.adopt_history(state, before, {f"{r['test_file']}::{r['test_function']}" for r in rows}), 0)

    def test_a_lead_by_a_files_name_leaves_the_fix_an_agent_named(self):
        state = _state(_entry("a", "2026-11-01", "2026-11-11", test_file="t/a.py", test_function="f", fix_pr="[#42](u)"))
        fix = lambda f: (ft.merge_state(state, [_row("t/a.py", "f", fix_pr=f)], "2026-11-12", "", exact=True),
                         state["active"]["t/a.py::f"]["fix_pr"])[1]
        self.assertEqual(fix(f"{ft._LEAD}[#86](v)"), "[#42](u)")
        self.assertEqual(fix("[#90](w)"), "[#90](w)")  # one an agent named
        self.assertEqual(fix(""), "")  # none, an agent says
        self.assertEqual(fix(f"{ft._LEAD}[#86](v)"), f"{ft._LEAD}[#86](v)")  # a lead where there is none
        self.assertEqual(fix(f"{ft._LEAD}[#91](x)"), f"{ft._LEAD}[#91](x)")  # a newer lead

    def test_an_archived_failure_comes_back_only_on_a_later_day(self):
        state = _state(archive=[["t/a.py::f", "2026-09-01", "2026-10-01", 2, 5, "old"]])
        ft.merge_state(state, [_row("t/a.py", "f", run="100")], "2026-09-15", "", exact=True)  # a day it already holds
        self.assertEqual((state["active"], len(state["archive"])), ({}, 1))
        ft.merge_state(state, [_row("t/a.py", "f", run="200")], "2026-11-12", "", exact=True)
        self.assertEqual(state["active"]["t/a.py::f"]["back_from"], "2026-10-01")

    def test_a_failure_archived_before_its_quiet_days_resumes(self):
        # Archived for the size bound, or a day merged again from before its archive: as long fails no comeback.
        for day, expected in (("2026-12-02", ("2026-10-01", None)), ("2026-12-03", ("2026-12-03", "2026-11-02"))):
            state = _state(archive=[["t/a.py::f", "2026-10-01", "2026-11-02", 2, 5, "old"]])
            ft.merge_state(state, [_row("t/a.py", "f", run="300")], day, "", exact=True)
            e = state["active"]["t/a.py::f"]
            self.assertEqual(((e["first_seen"], e.get("back_from")), e["fail_runs"], state["archive"]), (expected, ["300"], []))

    def test_a_date_in_the_agents_row_is_not_kept(self):
        state = _state()
        ft.merge_state(state, [_row("t/a.py", "f", day="2026-11-01", first_seen="2026-10-01")], TODAY, "")
        e = state["active"]["t/a.py::f"]
        self.assertEqual((e["first_seen"], e["last_seen"]), (TODAY, TODAY))  # code owns the dates (R4)


class RecordTableRunsTest(unittest.TestCase):
    def test_adds_runs_to_tracked_tests_and_resolves_same_file(self):
        state = _state(_entry("a", TODAY, TODAY, test_file="t/a.py", test_function="test_1", fail_runs=["100"]),
                       _entry("a", TODAY, TODAY, test_file="t/a.py", test_function="test_2", fail_runs=[]))
        added = ft.record_table_runs(state, [
            _analysis("101", 1, [("t/a.py", "test_1"), ("same file", "test_2"), ("t/new.py", "test_n")]),
            _analysis("100", 2, [("t/a.py", "test_1")]),
        ])
        self.assertEqual(added, 2)
        self.assertEqual(state["active"]["t/a.py::test_1"]["fail_runs"], ["100", "101"])
        self.assertEqual(state["active"]["t/a.py::test_2"]["fail_runs"], ["101"])
        self.assertNotIn("t/new.py::test_n", state["active"])  # only tracked tests are touched


class ApplyRunStatsTest(unittest.TestCase):
    # One ROCm image per scheduled run, as on pr-test-amd.yml: run ID →
    # [created_at, variant, listed among completed scheduled runs].
    RUNS = {
        "1": ["2026-11-10T01:10:00Z", "rocm10", True], "2": ["2026-11-10T13:10:00Z", "rocm10", True],
        "3": ["2026-11-10T19:00:00Z", "rocm724", True], "4": ["2026-11-11T01:10:00Z", "rocm10", True],
        "5": ["2026-11-11T13:10:00Z", "rocm10", True], "6": ["2026-11-11T19:00:00Z", "rocm724", True],
        "7": ["2026-11-12T01:10:00Z", "rocm10", True],
    }
    SINCE = "2026-10-01"

    def _stats(self, fail_runs, runs=None, since=SINCE):
        state = _state(_entry("a", TODAY, TODAY, fail_runs=fail_runs),
                       _entry("horizon", TODAY, TODAY, fail_runs=["7"]))
        ft.apply_run_stats(state, runs or self.RUNS, since)
        return state["active"]["test/a.py::test_x"]

    def test_counts_only_runs_of_the_images_it_failed_on(self):
        e = self._stats(["3", "6"])
        self.assertEqual((e["failed"], e["observed"], e["streak"], e["variants"]), (2, 2, 2, ["rocm724"]))
        self.assertEqual(e["first_seen"], "2026-11-10")  # moved back to the first failing run
        self.assertEqual(ft._notes_cell(e, TODAY), "broken · failed 2 of 2 runs on rocm724")

    def test_streak_counts_back_from_the_newest_run(self):
        e = self._stats(["1", "4", "5", "7"])
        self.assertEqual((e["observed"], e["streak"]), (5, 3))
        self.assertEqual(ft._notes_cell(e, TODAY),
                         "broken, last 3 runs in a row · failed 4 of 5 runs on rocm10")
        e = self._stats(["2", "7"])
        self.assertEqual((e["observed"], e["streak"], ft.classify(e, TODAY)), (4, 1, "flaky"))

    def test_runs_newer_than_any_analysis_are_not_counted_yet(self):
        state = _state(_entry("a", TODAY, TODAY, fail_runs=["1", "2"]))
        ft.apply_run_stats(state, self.RUNS, self.SINCE)
        e = state["active"]["test/a.py::test_x"]
        self.assertEqual((e["observed"], e["streak"]), (2, 2))

    def test_unlisted_failing_runs_count_by_their_own_time(self):
        runs = dict(self.RUNS)
        runs["8"] = ["2026-11-12T13:10:00Z", "rocm10", False]   # still running: the newest
        runs["0"] = ["2026-11-09T13:10:00Z", "rocm10", False]   # cancelled, older
        e = self._stats(["0", "5", "7", "8"], runs)
        # Window: 0 (failed), 1, 2, 4, 5 (failed), 7 (failed), 8 (failed).
        self.assertEqual((e["failed"], e["observed"], e["streak"]), (4, 7, 3))

    def test_failing_runs_before_the_window_are_not_counted(self):
        e = self._stats(["1", "4"], since="2026-11-11")
        self.assertEqual((e["failed"], e["observed"]), (1, 3))


class ArchiveQuietTest(unittest.TestCase):
    def test_archives_quiet_past_retention_and_drops_old_archive(self):
        state = _state(
            _entry("failing", "2026-08-01", TODAY),
            _entry("edge", "2026-10-01", "2026-10-13"),  # 30 days quiet: stays
            _entry("old", "2026-09-01", "2026-10-12", fail_runs=["1", "2"], observed=4),  # 31 days
            _entry("bad", "?", "not-a-date"),
            archive=[["t/gone.py::", "2026-01-01", "2026-05-01", 1, 1, "e"]],  # > 180 days
        )
        self.assertEqual(ft.archive_quiet(state, TODAY, 30), (1, 1))
        self.assertEqual(sorted(state["active"]), ["test/bad.py::test_x", "test/edge.py::test_x",
                                                   "test/failing.py::test_x"])
        self.assertEqual(state["archive"],
                         [["test/old.py::test_x", "2026-09-01", "2026-10-12", 2, 4, "AssertionError"]])
        # A failure still red keeps its original first_seen.
        self.assertEqual(state["active"]["test/failing.py::test_x"]["first_seen"], "2026-08-01")


class FixPrsByJobTest(unittest.TestCase):
    def test_reads_the_in_flight_fix_line_in_its_variants(self):
        analyses = [
            {"job_id": 1, "analysis": "- In-flight fix: ✅ [#49711](https://github.com/sgl-project/sglang/pull/49711) (open)"},
            {"job_id": 2, "analysis": "**In-flight fix:** ✅ [radixark/miles#4803](https://github.com/radixark/miles/pull/4803)"},
            {"job_id": 3, "analysis": "In-flight fix: ❌ none found"},
            {"job_id": 4, "analysis": "In-flight fix: ✅ landed upstream"},
        ]
        self.assertEqual(ft.fix_prs_by_job(analyses), {
            "1": "[#49711](https://github.com/sgl-project/sglang/pull/49711)",
            "2": "[radixark/miles#4803](https://github.com/radixark/miles/pull/4803)",
            "3": "",
        })


class TruncateTest(unittest.TestCase):
    def test_cut_never_leaves_a_backslash_before_the_cell_pipe(self):
        text = "a" * 108 + "| tail"
        out = ft._one_line(text)
        self.assertFalse(out[:-1].endswith("\\"), out[-5:])
        entry = _entry("a", TODAY, TODAY, error="b" * 78 + "\\| tail")
        self.assertFalse(ft._archive_row(entry)[5][:-1].endswith("\\"))


class RenderTest(unittest.TestCase):
    def _body(self):
        state = _state(
            _entry("old_broken", "2026-11-01", TODAY, fail_runs=["1", "2", "3"], observed=3, streak=3,
                   variants=["rocm724"], job_name="job-a",
                   job_url="https://github.com/sgl-project/sglang/actions/runs/3/job/30",
                   fix_pr="[#9](https://github.com/sgl-project/sglang/pull/9)"),
            _entry("new", TODAY, TODAY, test_file="test/sub/new.py"),
            _entry("quiet", "2026-11-01", "2026-11-05", fail_runs=["1", "2"], observed=6),
            archive=[["t/z.py::f", "2026-09-01", "2026-09-02", 2, 5, "old error"]],
        )
        return ft.render_body(WF, "PR Test (AMD)", state, SNAPSHOT, DAILY)

    def test_layout_follows_17050(self):
        body = self._body()
        self.assertIn("**Last auto-update:** 2026-11-12 07:26 UTC — 1 broken, 0 flaky, 1 new, "
                      "2 no longer failing", body)
        self.assertIn(f"- **[Daily report]({DAILY})**", body)
        self.assertIn(f"- **[CI Failure Monitor]({ft.CI_FAILURE_MONITOR_URL})**", body)
        self.assertIn(f"- **[Nightly CI dashboard]({ft.NIGHTLY_DASHBOARD_URL})**", body)
        self.assertIn("| Fix PR (from AI analysis, may be wrong) |", body)
        self.assertNotIn("| ID |", body)

    def test_rows_link_the_job_and_count_runs(self):
        body = self._body()
        self.assertIn("| 2026-11-01 | `old_broken.py::test_x` "
                      "| [job-a](https://github.com/sgl-project/sglang/actions/runs/3/job/30) "
                      "| AssertionError | broken · failed 3 of 3 runs on rocm724 "
                      "| [#9](https://github.com/sgl-project/sglang/pull/9) | — |", body)
        self.assertIn("| 2026-11-05 | `quiet.py::test_x` — AssertionError "
                      "(failed 2 of 6 runs since 2026-11-01) | - |", body)
        self.assertIn("`z.py::f` — old error (failed 2 of 5 runs since 2026-09-01)", body)

    def test_a_job_level_failure_keeps_its_whole_name(self):
        self.assertEqual(ft._test_cell("S (rocm10): step: Cancel jobs on failure/cancel", "RuntimeError: x"),
                         "`S (rocm10): step: Cancel jobs on failure/cancel::RuntimeError: x`")

    def test_a_pipe_in_a_name_stays_in_its_cell(self):
        self.assertEqual(ft._test_cell("t/a.py", "test_op[a|b]"), "`a.py::test_op[a\\|b]`")

    def test_step_names_keep_their_slashes(self):
        self.assertEqual(ft._test_cell("step: Build sgl-kernel / install", ""),
                         "`step: Build sgl-kernel / install`")
        self.assertEqual(ft._test_cell("test/registered/a/test_b.py", "f"), "`test_b.py::f`")

    def test_newest_failures_first(self):
        failing = self._body().split("## Currently failing")[1].split("**Notes:**")[0]
        self.assertLess(failing.index("new.py"), failing.index("old_broken.py"))

    def _many(self, last):
        pr = "[#9](https://github.com/sgl-project/sglang/pull/9)"
        return _state(
            _entry("big", "2026-11-03", last, "E1", test_function="test_a", fail_runs=["1", "2"],
                   failed=2, observed=2, streak=2, variants=["rocm10"], job_name="job-a"),
            _entry("big", "2026-11-01", last, "E2", test_function="test_b", fail_runs=["1", "2", "3"],
                   failed=3, observed=3, streak=3, variants=["rocm10"], job_name="job-b", fix_pr=pr),
            _entry("big", last, last, "E1", test_function="test_c", fix_pr=pr),
            _entry("other", "2026-11-02", last),
        )

    def test_a_file_with_several_failing_tests_is_one_row(self):
        body = ft.render_body(WF, "PR Test (AMD)", self._many(TODAY), SNAPSHOT, DAILY)
        failing = body.split("## Currently failing")[1].split("**Notes:**")[0]
        # The worst test's row (broken, most failed runs), the oldest date, every fix PR once.
        self.assertIn("| 2026-11-01 | `big.py` (3 failures: 2 broken, 1 new) | job-b "
                      "| E2 (the others' errors differ) | worst: broken · failed 3 of 3 runs on rocm10 "
                      "| [#9](https://github.com/sgl-project/sglang/pull/9) | — |", failing)
        self.assertEqual(failing.count("big.py"), 1)
        self.assertIn("`other.py::test_x`", failing)
        # Sorted by the date each row shows; the counts stay per test.
        self.assertLess(failing.index("other.py"), failing.index("big.py"))
        self.assertIn("2 broken, 0 flaky, 2 new, 0 no longer failing", body)

    def test_a_file_is_grouped_by_the_name_its_row_shows(self):
        # One file under two spellings of its path, and failing as a whole: one row, three failures.
        state = _state(
            _entry("x", TODAY, TODAY, test_file="python/sglang/m/test_v.py", test_function="test_a"),
            _entry("x", TODAY, TODAY, test_file="m/test_v.py", test_function="test_b"),
            _entry("x", TODAY, TODAY, test_file="m/test_v.py", test_function=""),
        )
        failing = ft.render_body(WF, "PR Test (AMD)", state, SNAPSHOT, DAILY).split("**Notes:**")[0]
        self.assertIn("| `test_v.py` (3 failures: 3 new) |", failing)
        self.assertEqual(failing.count("test_v.py"), 1)

    def test_a_file_with_several_fixed_tests_is_one_line(self):
        body = ft.render_body(WF, "PR Test (AMD)", self._many("2026-11-05"), SNAPSHOT, DAILY)
        fixed = body.split("No longer failing")[1]
        self.assertIn("| 2026-11-05 | `big.py` (3 failures) — E1 (since 2026-11-01) "
                      "| [#9](https://github.com/sgl-project/sglang/pull/9) |", fixed)
        self.assertEqual(fixed.count("big.py"), 1)
        self.assertIn("`other.py::test_x` — AssertionError", fixed)

    def test_the_parameters_of_a_test_count_once(self):
        # The ledger keeps each parameter as a failure of its own (147 of one file on Dec 21); the
        # counts show each test once, in its worst parameter's state, as the analyses' names did.
        state = _state(
            _entry("qsa", "2026-11-01", TODAY, test_function="test_f[a]", fail_runs=["1", "2"], streak=2),
            _entry("qsa", "2026-11-01", TODAY, test_function="test_f[b]"),
            _entry("qsa", TODAY, TODAY, test_function="test_g[x]"),
            _entry("qsa", "2026-11-01", "2026-11-05", test_function="test_f[c]"),  # its test still fails
            _entry("one", TODAY, TODAY, test_function="test_h[1]"),
            _entry("one", TODAY, TODAY, test_function="test_h[2]"),
            _entry("quiet", "2026-11-01", "2026-11-05", test_function="test_q[1]"),
            _entry("quiet", "2026-11-01", "2026-11-05", test_function="test_q[2]"),
        )
        body = ft.render_body(WF, "PR Test (AMD)", state, SNAPSHOT, DAILY)
        self.assertIn("— 1 broken, 0 flaky, 2 new, 1 no longer failing", body)
        failing = body.split("## Currently failing")[1].split("**Notes:**")[0]
        self.assertIn("| `qsa.py` (2 failures: 1 broken, 1 new) |", failing)
        self.assertIn("| `one.py::test_h` (1 failure: 1 new) |", failing)  # one test: the row names it
        self.assertIn("<summary><h2>No longer failing (1, click to expand)</h2></summary>", body)
        self.assertIn("| `quiet.py::test_q` (1 failure) — AssertionError (since 2026-11-01) | - |", body)
        self.assertNotIn("test_f[c]", body)  # its test still fails: it is no test that no longer fails

    def test_a_failure_outside_a_test_keeps_its_whole_cause(self):
        # A job-level failure is named by its exception, whose brackets are no parameters.
        state = _state(
            _entry("s", TODAY, TODAY, test_file="S (rocm10): step: Run test", test_function="OSError: [Errno 28] No space"),
            _entry("s", TODAY, TODAY, test_file="S (rocm10): step: Run test", test_function="OSError: [Errno 2] No such file"),
        )
        self.assertIn("— 0 broken, 0 flaky, 2 new,", ft.render_body(WF, "PR Test (AMD)", state, SNAPSHOT, DAILY))


class RenderBoundedBodyTest(unittest.TestCase):
    def _state(self, n_quiet, n_archive=0):
        quiet = [
            _entry(f"q{i:03d}", "2026-11-01", f"2026-11-{1 + i % 10:02d}", "E" * 100)
            for i in range(n_quiet)
        ]
        archive = [
            [f"t/a{i}.py::", "2026-09-01", f"2026-09-{1 + i % 20:02d}", 1, 1, "E" * 60]
            for i in range(n_archive)
        ]
        return _state(_entry("failing", "2026-11-01", TODAY), *quiet, archive=archive)

    def test_fits_without_dropping(self):
        state = self._state(3, 3)
        body, dropped = ft.render_bounded_body(WF, "PR Test (AMD)", state, SNAPSHOT, DAILY)
        self.assertEqual(dropped, 0)
        self.assertEqual((len(state["active"]), len(state["archive"])), (4, 3))

    def test_sheds_oldest_archive_first(self):
        state = self._state(40, 40)
        full = len(ft.render_body(WF, "PR Test (AMD)", state, SNAPSHOT, DAILY).encode("utf-8"))
        archive_last = sorted(a[2] for a in state["archive"])
        body, dropped = ft.render_bounded_body(
            WF, "PR Test (AMD)", state, SNAPSHOT, DAILY, max_bytes=full - 1500,
        )
        self.assertLessEqual(len(body.encode("utf-8")), full - 1500)
        self.assertGreater(dropped, 0)
        self.assertEqual(len(state["active"]), 41)  # the archive alone covered it
        self.assertLessEqual(archive_last[dropped - 1], min(a[2] for a in state["archive"]))

    def test_then_archives_oldest_quiet(self):
        state = self._state(40)
        full = len(ft.render_body(WF, "PR Test (AMD)", state, SNAPSHOT, DAILY).encode("utf-8"))
        quiet_before = {k: e["last_seen"] for k, e in state["active"].items()}
        body, _ = ft.render_bounded_body(
            WF, "PR Test (AMD)", state, SNAPSHOT, DAILY, max_bytes=full - 1500,
        )
        self.assertLessEqual(len(body.encode("utf-8")), full - 1500)
        self.assertIn("test/failing.py::test_x", state["active"])
        gone = [k for k in quiet_before if k not in state["active"]]
        self.assertTrue(gone)
        kept = [e["last_seen"] for e in state["active"].values() if e["last_seen"] != TODAY]
        self.assertLessEqual(max(quiet_before[k] for k in gone), min(kept))

    def test_raises_when_todays_failures_alone_do_not_fit(self):
        state = _state(_entry("failing", "2026-11-01", TODAY))
        with self.assertRaises(ValueError):
            ft.render_bounded_body(WF, "PR Test (AMD)", state, SNAPSHOT, DAILY, max_bytes=100)


class StateBlobTest(unittest.TestCase):
    def test_the_state_is_stored_compressed_and_read_back(self):
        state = _state(*[_entry(f"t{i:03d}", TODAY, TODAY, "E --> " * 20) for i in range(200)])
        body = ft.render_body(WF, "PR Test (AMD)", state, SNAPSHOT, DAILY)
        self.assertEqual(ft.load_state(body), state)
        # The text after the marker is base64: nothing in it can close the comment early.
        blob = body.split(ft.STATE_PREFIX, 1)[1].split(ft.STATE_SUFFIX, 1)[0].strip()
        self.assertRegex(blob, r"^z:[A-Za-z0-9+/=]+$")
        plain = len(json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        self.assertLess(len(blob), plain // 3)

    def test_a_body_with_plain_json_state_is_still_read(self):
        state = _state(_entry("old", "2026-11-01", TODAY))
        body = f"{ft.STATE_PREFIX}\n{json.dumps(state)}\n{ft.STATE_SUFFIX}"
        self.assertEqual(ft.load_state(body), state)

    def test_a_corrupt_compressed_state_starts_empty(self):
        for blob in ("z:not-base64-zlib", "z:" + base64.b64encode(b"not zlib").decode()):
            body = f"{ft.STATE_PREFIX}\n{blob}\n{ft.STATE_SUFFIX}"
            self.assertEqual(ft.load_state(body)["active"], {})

    def test_a_day_of_220_failures_fits(self):
        # sgl-project/sglang#45847 on 2026-12-06: 293,415 bytes with the state as plain JSON.
        state = _state(*[
            _entry(f"registered/suite_{i % 40:02d}/test_case_{i:03d}", TODAY, TODAY,
                   f"RuntimeError: step {i * 7919 % 1000} failed in kernel {i * 104729 % 9973} " + "x" * 60,
                   test_function=f"TestCase{i:03d}.test_path_{i * 31 % 997}",
                   cluster=f"cluster {i % 25}: the server did not start on image {i % 4}",
                   job_name=f"stage-b-test-{i % 9}-gpu-amd (rocm{i % 3}, linux-mi35x, {i % 12})",
                   job_url=f"https://github.com/sgl-project/sglang/actions/runs/47{i * 7919:09d}/job/14{i * 104729:010d}",
                   job_id=14_000_000_000 + i * 104729,
                   detail_url=f"{DAILY}#job-14{i * 104729:010d}",
                   fail_runs=[str(47_000_000_000 + (i + k) * 7919) for k in range(4)],
                   fix_pr=f"[#{55000 + i}](https://github.com/sgl-project/sglang/pull/{55000 + i})")
            for i in range(220)
        ])
        plain = len(json.dumps(state, ensure_ascii=False).encode("utf-8"))
        body, dropped = ft.render_bounded_body(WF, "PR Test (AMD)", state, SNAPSHOT, DAILY)
        self.assertEqual((dropped, len(state["active"])), (0, 220))
        self.assertLessEqual(len(body.encode("utf-8")), ft.MAX_BODY_BYTES)
        # The same day did not fit while the state was plain JSON.
        self.assertGreater(len(body.encode("utf-8")) - len(ft._state_blob(state)) + plain, ft.MAX_BODY_BYTES)


class RunListTest(unittest.TestCase):
    def test_scheduled_runs_keeps_completed_passes_and_failures(self):
        page = {"workflow_runs": [
            {"id": 1, "created_at": "a", "conclusion": "failure"},
            {"id": 2, "created_at": "b", "conclusion": "cancelled"},
            {"id": 3, "created_at": "c", "conclusion": "success"},
        ]}
        with patch.object(ft, "gh_get", return_value=_resp(page)) as get:
            self.assertEqual(ft.scheduled_runs("t", WF, "2026-10-01"), [("1", "a"), ("3", "c")])
        params = get.call_args.kwargs["params"]
        self.assertEqual((params["event"], params["branch"], params["created"]),
                         ("schedule", "main", ">=2026-10-01"))

    def test_collect_runs_reads_each_variant_once_and_fetches_unlisted_runs(self):
        state = _state(_entry("a", TODAY, TODAY, fail_runs=["5", "9"]))
        jobs = _resp({"jobs": [{"name": "stage-a (rocm724, linux-mi35x)"}]})
        run9 = _resp({"created_at": "z", "status": "in_progress"})
        run9.status_code = 200

        def fake_get(url, **kw):
            return run9 if url.endswith("/runs/9") else jobs

        with patch.object(ft, "gh_get", side_effect=fake_get) as get:
            out = ft.collect_runs("t", state, [("5", "c")])
            self.assertEqual(out, {"5": ["c", "rocm724", True], "9": ["z", "rocm724", False]})
            # The finished run is cached; the running one is looked up again.
            self.assertEqual(state["runs"], {"5": ["c", "rocm724"]})
            calls = get.call_count
            ft.collect_runs("t", state, [("5", "c")])
            self.assertEqual(get.call_count, calls + 2)

    def test_collect_runs_skips_a_deleted_run(self):
        state = _state(_entry("a", TODAY, TODAY, fail_runs=["9"]))
        gone = _resp({})
        gone.status_code = 404
        with patch.object(ft, "gh_get", return_value=gone):
            self.assertEqual(ft.collect_runs("t", state, []), {})


class BackfillRunsTest(unittest.TestCase):
    def test_rebuilds_runs_from_daily_issues_since_first_seen(self):
        state = ft.upgrade_state({"version": 2, "active": {"t/a.py::f": {
            "test_file": "t/a.py", "test_function": "f", "first_seen": "2026-11-10",
            "last_seen": TODAY, "job_url": "https://github.com/sgl-project/sglang/actions/runs/300/job/1"}}})
        issues = [
            {"number": 1, "title": "[CI Monitor] Daily Report - 2026-11-09"},
            {"number": 2, "title": "[CI Monitor] Daily Report - 2026-11-11"},
            {"number": 3, "title": "Something else"},
        ]
        tables = {2: {WF: [_analysis("200", 7, [("t/a.py", "f")])]}}
        with patch.object(ft, "gh_get", return_value=_resp(issues)), \
             patch.object(ft, "collect_tracked_analyses",
                          side_effect=lambda t, r, n: tables.get(n, {WF: []})) as collect:
            ft.backfill_runs("t", "b/r", state, WF)
        self.assertEqual([c.args[2] for c in collect.call_args_list], [2])
        self.assertEqual(state["active"]["t/a.py::f"]["fail_runs"], ["200", "300"])
        self.assertFalse(ft.needs_backfill(state))


class UpdateOneWorkflowTest(unittest.TestCase):
    ROWS = [{"workflow": WF, "test_file": "test/a.py", "test_function": "test_a", "error": "boom"}]

    def setUp(self):
        runs = patch.object(ft, "scheduled_runs", return_value=[])
        runs.start()
        self.addCleanup(runs.stop)

    def test_body_that_was_not_saved_raises(self):
        # GitHub answers 200 to an oversized body and keeps the old one.
        reads = [{"body": ""}, {"body": "stale"}, {"body": "stale"}]
        with patch.object(ft, "find_or_create_tracker_issue", return_value=45847), \
             patch.object(ft, "get_issue", side_effect=reads), \
             patch.object(ft, "update_issue_body"), \
             patch.object(ft.time, "sleep") as sleep:
            with self.assertRaises(RuntimeError):
                ft.update_one_workflow("t", WF, CFG, "bingxche/sglang-ci-bot", 287, self.ROWS, SNAPSHOT)
        sleep.assert_called_with(ft.READ_BACK_DELAY_SECS)

    def test_lagging_first_read_back_is_retried(self):
        sent = {}
        reads = iter([{"body": ""}, {"body": "stale"}])

        def fake_get(token, repo, num):
            return next(reads, None) or {"body": sent["body"]}

        with patch.object(ft, "find_or_create_tracker_issue", return_value=45847), \
             patch.object(ft, "get_issue", side_effect=fake_get), \
             patch.object(ft, "update_issue_body",
                          side_effect=lambda t, r, n, b: sent.setdefault("body", b)), \
             patch.object(ft.time, "sleep"):
            self.assertEqual(
                ft.update_one_workflow("t", WF, CFG, "bingxche/sglang-ci-bot", 287, self.ROWS, SNAPSHOT),
                45847,
            )

    def test_saved_body_returns_issue(self):
        captured = {}

        def fake_get(token, repo, num):
            if "sent" in captured:
                return {"body": captured["sent"]}
            return {"body": ""}

        with patch.object(ft, "find_or_create_tracker_issue", return_value=45847), \
             patch.object(ft, "get_issue", side_effect=fake_get), \
             patch.object(ft, "update_issue_body",
                          side_effect=lambda t, r, n, b: captured.setdefault("sent", b)):
            self.assertEqual(
                ft.update_one_workflow("t", WF, CFG, "bingxche/sglang-ci-bot", 287, self.ROWS, SNAPSHOT),
                45847,
            )
        self.assertIn("test/a.py::test_a", ft.load_state(captured["sent"])["active"])

    def test_the_analyses_tracker_is_the_ledgers_no_more(self):
        sent = {"body": ft.render_body(WF, "x", {**_state(), "source": "ledger", "exact": True}, SNAPSHOT, DAILY)}
        with patch.object(ft, "find_or_create_tracker_issue", return_value=45847), \
             patch.object(ft, "get_issue", side_effect=lambda t, r, n: {"body": sent["body"]}), \
             patch.object(ft, "update_issue_body", side_effect=lambda t, r, n, b: sent.update(body=b)):
            ft.update_one_workflow("t", WF, CFG, "bingxche/sglang-ci-bot", 287, self.ROWS, SNAPSHOT)
        self.assertNotIn("source", ft.load_state(sent["body"]))  # a return to the ledger merges all its days
        self.assertTrue(ft.load_state(sent["body"])["exact"])  # its names as they ran


class FindTrackerIssueTest(unittest.TestCase):
    TITLE = CFG["title"]

    def _issue(self, num, updated, title=None, state="open"):
        return {"number": num, "title": title or self.TITLE, "updated_at": updated, "state": state}

    def test_label_listing_wins_without_search(self):
        listing = [self._issue(45847, "2026-10-25T12:07:09Z")]
        with patch.object(ft, "gh_get", return_value=_resp(listing)) as get:
            self.assertEqual(ft.find_tracker_issue("t", self.TITLE), 45847)
        self.assertEqual(get.call_count, 1)
        self.assertIn("/repos/sgl-project/sglang/issues", get.call_args.args[0])
        with patch.object(ft, "gh_get", return_value=_resp(listing)) as get:  # a shadow in the bot repo
            self.assertEqual(ft.find_tracker_issue("t", self.TITLE, "b/r", ft.SHADOW_LABEL), 45847)
        self.assertIn("/repos/b/r/issues", get.call_args.args[0])
        self.assertEqual(get.call_args.kwargs["params"]["labels"], ft.SHADOW_LABEL)

    def test_falls_back_to_search_when_label_is_missing(self):
        responses = [_resp([]), _resp({"items": [self._issue(45847, "2026-10-25T12:07:09Z")]})]
        with patch.object(ft, "gh_get", side_effect=responses) as get:
            self.assertEqual(ft.find_tracker_issue("t", self.TITLE), 45847)
        self.assertIn("search", get.call_args.args[0])

    def test_none_when_nothing_matches(self):
        responses = [_resp([self._issue(1, "x", title="other")]), _resp({"items": []})]
        with patch.object(ft, "gh_get", side_effect=responses):
            self.assertIsNone(ft.find_tracker_issue("t", self.TITLE))

    def test_duplicates_pick_the_oldest_open_issue(self):
        # Stable whatever gets commented on; a closed one is skipped even if
        # the listing still returns it.
        listing = [
            self._issue(45847, "2026-11-12T00:00:00Z"),
            self._issue(45835, "2026-11-12T00:00:01Z"),
            self._issue(37451, "2026-11-12T00:00:02Z", state="closed"),
        ]
        with patch.object(ft, "gh_get", return_value=_resp(listing)):
            self.assertEqual(ft.find_tracker_issue("t", self.TITLE), 45835)


class MainExitCodeTest(unittest.TestCase):
    def _main(self, results, *extra, env=None):
        argv = ["failure_tracker.py", "--bot-repo", "b/r", "--github-token", "t", *extra]
        with patch.object(sys, "argv", argv), patch.dict("os.environ", env or {"LEDGER_TOKEN": "w"}), \
             patch.object(ft, "update_trackers", return_value=results) as agent, \
             patch.object(ft, "update_ledger_trackers", return_value=results) as shadow:
            code = ft.main()
        self.assertEqual((agent.called, shadow.called), (not extra, bool(extra)))
        return code

    def test_upstream_from_the_ledger(self):
        argv = ["failure_tracker.py", "--bot-repo", "b/r", "--github-token", "t", "--from-ledger", "--upstream"]
        with patch.object(sys, "argv", argv), patch.dict("os.environ", {"LEDGER_TOKEN": "w"}), \
             patch.object(ft, "update_ledger_trackers", return_value={WF: 45847}) as ledger_path:
            self.assertEqual(ft.main(), 0)
        self.assertEqual((ledger_path.call_args.args, ledger_path.call_args.kwargs),
                         (("t", "b/r", "w"), {"upstream": True}))
        with patch.object(sys, "argv", argv[:-2] + ["--upstream"]), self.assertRaises(SystemExit):
            ft.main()  # the analyses' trackers are upstream already

    def test_the_shadow_has_no_date_of_its_own(self):
        argv = ["failure_tracker.py", "--bot-repo", "b/r", "--github-token", "t", "--from-ledger", "--date", "2026-12-10"]
        with patch.object(sys, "argv", argv), patch.object(ft, "update_ledger_trackers") as shadow, \
                self.assertRaises(SystemExit):
            ft.main()
        shadow.assert_not_called()

    def test_the_shadow_needs_the_bot_repos_own_token(self):
        import os
        with patch.dict("os.environ", {}, clear=False):
            os.environ.pop("LEDGER_TOKEN", None)
            argv = ["failure_tracker.py", "--bot-repo", "b/r", "--github-token", "t", "--from-ledger"]
            with patch.object(sys, "argv", argv), patch.object(ft, "update_ledger_trackers") as shadow:
                self.assertEqual(ft.main(), 1)
            shadow.assert_not_called()

    def test_failed_tracker_fails_the_step(self):
        self.assertEqual(self._main({WF: None}), 1)
        self.assertEqual(self._main({WF: None}, "--from-ledger"), 1)

    def test_success_and_no_daily_issue_pass(self):
        self.assertEqual(self._main({WF: 45847}), 0)
        self.assertEqual(self._main({}), 0)
        self.assertEqual(self._main({WF: 5}, "--from-ledger"), 0)


def _rec(jid, day, failures=(), *, error=None, pr=0, event="schedule", workflow=WF):
    return {"job_id": jid, "run_id": 1000 + jid, "repo": "sgl-project/sglang", "workflow": workflow, "event": event, "pr": pr,
            "name": f"stage-b-test-1-gpu-amd (rocm10, linux-mi300-1gpu-sglang, {jid})", "conclusion": "failure",
            "completed_at": f"{day}T03:00:00Z", "url": f"https://github.com/sgl-project/sglang/actions/runs/{1000 + jid}/job/{jid}",
            "failures": [{"file": f, "name": n, "error": e, "context": ""} for f, n, e in failures], "error": error}


SUITE = "stage-b-test-1-gpu-amd (rocm10)"  # _rec()'s jobs, without partition or runner


class LedgerRowsTest(unittest.TestCase):
    RECS = [
        _rec(1, "2026-11-11", [("test/registered/a/test_a.py", "TestA.test_x", "AssertionError: 1 != 2")]),
        _rec(2, "2026-11-12", error={"kind": "step-failed", "steps": ["Run test"], "exception": "RuntimeError: x", "excerpt": ""}),
        _rec(3, "2026-11-12", error={"kind": "step-failed", "steps": ["Run test"], "infra": "runner lost",  # shut down: its step cancelled
                                     "excerpt": "The runner has received a shutdown signal."}),
        _rec(4, "2026-11-12", error={"kind": "timed-out", "steps": ["Run test"], "excerpt": "timed out after 60 minutes"}),
        _rec(8, "2026-11-12", error={"kind": "runner-lost", "steps": [], "excerpt": ""}),
        _rec(9, "2026-11-12", error={"kind": "step-failed", "steps": ["Run test"], "infra": "disk full", "excerpt": "No space left"}),
        _rec(10, "2026-11-12", [("test/registered/b/test_b.py", "test_y", "AssertionError: @someone <!-- hidden -->")]),
        _rec(11, "2026-11-12", error={"kind": "cancelled", "steps": [], "excerpt": ""}),  # while it waited for a runner
        _rec(12, "2026-11-12", error={"kind": "step-failed", "steps": ["Run test"], "exception": "RuntimeError: worker 3 died",
                                      "excerpt": "The action 'Run test' has timed out after 60 minutes."}),
        _rec(5, "2026-11-12", [("test/registered/a/test_a.py", "TestA.test_x", "x")], pr=123),
        _rec(6, "2026-11-12", [("test/registered/a/test_a.py", "TestA.test_x", "x")], event="workflow_dispatch"),
        _rec(7, "2026-11-12", [("test/registered/a/test_a.py", "TestA.test_x", "x")], workflow="nightly-test-amd.yml"),
    ]

    def test_every_failure_of_the_scheduled_runs_on_main_is_a_row(self):
        import ledger
        key = ledger.incident_keys(self.RECS[0])[0][0]
        crash = ledger.incident_keys(self.RECS[1])[0][0]
        fixes = {key: ("R700", {"repo": "sgl-project/sglang", "number": 9, "by": "agent"}, True),
                 crash: ("R701", {"repo": "sgl-project/sgl-amd-mono", "number": 5, "by": "code"}, False)}
        from datetime import datetime, timezone
        now = datetime(2026, 11, 13, 2, 0, tzinfo=timezone.utc)  # job 1 ended over a day ago, the others in it
        rows = ft.ledger_rows(list(reversed(self.RECS)), WF, fixes, now)
        got = [(r["day"], r["test_file"], r["test_function"], r["error"], r["cluster"], r.get("fix_pr", "kept"), r["job_id"]) for r in rows]
        self.assertEqual(got, [
            ("2026-11-11", "test/registered/a/test_a.py", "TestA.test_x", "AssertionError: 1 != 2", "R700",
             "[#9](https://github.com/sgl-project/sglang/pull/9)", 1),
            ("2026-11-13", f"{SUITE}: step: Run test", "RuntimeError: x", "RuntimeError: x", "R701",
             "⚠️ [sgl-project/sgl-amd-mono#5](https://github.com/sgl-project/sgl-amd-mono/pull/5)", 2),
            ("2026-11-13", f"{SUITE}: runner lost during Run test", "", "runner lost: The runner has received a shutdown signal.", "", "kept", 3),
            ("2026-11-13", f"{SUITE}: timed out in Run test", "", "timed out: timed out after 60 minutes", "", "kept", 4),  # apart from 9's
            ("2026-11-13", f"{SUITE}: runner lost", "", "runner-lost", "", "kept", 8),  # a lost runner fails no step
            ("2026-11-13", f"{SUITE}: step: Run test", "", "disk full: No space left", "", "kept", 9),
            ("2026-11-13", "test/registered/b/test_b.py", "test_y", "AssertionError: @\u200bsomeone &lt;!-- hidden --&gt;", "", "kept", 10),
            ("2026-11-13", f"{SUITE}: cancelled", "", "cancelled", "", "kept", 11),
            # Its cause as the ledger keys it: the exception its timed-out step showed last.
            ("2026-11-13", f"{SUITE}: step: Run test", "RuntimeError: worker 3 died", "timed out: RuntimeError: worker 3 died", "", "kept", 12),
        ])
        self.assertEqual(rows[0]["job_url"], "https://github.com/sgl-project/sglang/actions/runs/1001/job/1")
        state = _state()
        ft.merge_state(state, rows, "2026-11-12", "", exact=True)  # as update_ledger_trackers() merges them
        self.assertEqual(sorted(state["active"]), [f"{SUITE}: cancelled::", f"{SUITE}: runner lost during Run test::", f"{SUITE}: runner lost::",
                                                   f"{SUITE}: step: Run test::", f"{SUITE}: step: Run test::RuntimeError: worker 3 died",
                                                   f"{SUITE}: step: Run test::RuntimeError: x", f"{SUITE}: timed out in Run test::",
                                                   "test/registered/a/test_a.py::TestA.test_x", "test/registered/b/test_b.py::test_y"])

    def test_fixes_are_the_summarys_per_display_id(self):
        import tempfile
        import ledger
        import ledger_render as lr
        from datetime import datetime, timezone
        now = datetime(2026, 11, 12, 10, 0, tzinfo=timezone.utc)
        recs = [_rec(1, "2026-11-12", [("test/registered/a/test_a.py", "TestA.test_x", "AssertionError: 1 != 2")])]
        incs = ledger.build_incidents(recs)
        state = {"incidents": incs, "problems": ledger.group_problems(incs), "next_rid": 0, "updated": "2026-11-12T09:00:00Z"}
        ledger.assign_groups(state, 700)
        (rid,) = {p["group"] for p in state["problems"].values()}
        with tempfile.TemporaryDirectory() as d:
            store = ledger.LocalStore(d)
            store.put("problems.json", state, None, "")
            store.put("jobs/2026-11-12.json", {"1": recs[0]}, None, "")
            store.put("notes.json", {"problems": {rid: {"fix": {"repo": "sgl-project/sglang", "number": 9}}}}, None, "")
            with patch.object(lr, "pr_state_reader", return_value=None):
                fixes = ft.ledger_fixes("t", store, now, set(incs), recs)
                self.assertEqual(ft.ledger_fixes("t", store, now, {"other"}, recs), {})  # only the problems asked about
        self.assertEqual({k: (r, f["number"], f["by"], noted) for k, (r, f, noted) in fixes.items()}, {next(iter(incs)): (rid, 9, "agent", True)})
        rows = ft.ledger_rows(recs, WF, {k: (rid, None, False) for k in incs}, now)
        self.assertNotIn("fix_pr", rows[0])  # no notes yet: the fix PR the tracker had stays
        rows = ft.ledger_rows(recs, WF, {k: (rid, None, True) for k in incs}, now)
        self.assertEqual(rows[0]["fix_pr"], "")  # the notes name none


class UpdateLedgerTrackersTest(unittest.TestCase):
    def _run(self, recs, now, ticks=1, updated_at="", body="", anchored=None):
        import ledger
        sent, asked = {"body": body} if body else {}, []
        # The job blocks the daily issue holds: every job's, unless the test says otherwise.
        ids = [r["job_id"] for r in recs] if anchored is None else anchored
        blocks = [{"body": "".join(f'<a id="job-{j}"></a>' for j in ids)}]

        def load_jobs(store, until, days):
            asked.append(days)
            return recs

        def fake_get(token, repo, num):
            self.assertEqual((token, repo), ("w", "b/r"))
            return {"body": sent.get("body", ""), "updated_at": updated_at}

        merged = []  # the oldest day of the jobs each tick merged

        def rows(recs, *args):
            merged.append(min(r["completed_at"][:10] for r in recs))
            return real_rows(recs, *args)

        real_rows = ft.ledger_rows
        with patch.object(ledger, "GitHubStore") as store, patch.object(ledger, "load_jobs", side_effect=load_jobs), \
             patch.object(ft, "find_daily_issue", return_value=287), patch.object(ft, "ledger_fixes", return_value={}), \
             patch.object(ft, "find_or_create_tracker_issue", return_value=5) as find, \
             patch.object(ft, "get_issue", side_effect=fake_get), patch.object(ft, "scheduled_runs", return_value=[]) as runs, \
             patch.object(ft, "collect_runs", return_value={}), patch.object(ft, "ledger_rows", side_effect=rows), \
             patch.object(ft, "update_issue_body", side_effect=lambda t, r, n, b: sent.update(token=t, repo=r, body=b)), \
             patch.object(ft, "get_issue_comments", return_value=blocks) as comments:
            for _ in range(ticks):
                self.assertEqual(ft.update_ledger_trackers("t", "b/r", "w", now), {WF: 5})
        self.assertEqual(comments.call_args.args, ("w", "b/r", 287))  # today's issue, with the bot repo's token
        self.merged = merged
        self.assertEqual(store.call_args.args, ("w", "b/r"))  # the bot repo's own token for the ledger and the issue
        self.assertEqual(runs.call_args.args[0], "t")  # sglang's runs with the reading one
        self.assertEqual((sent["token"], sent["repo"]), ("w", "b/r"))  # never the upstream repo
        self.assertEqual(find.call_args.args[:2], ("w", {"title": "[Failure Tracker] PR Test (AMD) (shadow, from the CI ledger)",
                                                         "display": "PR Test (AMD) (shadow, from the CI ledger)"}))
        self.assertEqual(find.call_args.kwargs, {"repo": "b/r", "label": ft.SHADOW_LABEL})
        return ft.load_state(sent["body"]), asked, sent["body"]

    def test_a_new_shadow_takes_the_ledgers_days_and_later_ticks_those_since_the_last(self):
        from datetime import datetime, timezone
        now = datetime(2026, 11, 12, 10, 0, tzinfo=timezone.utc)
        recs = [_rec(1, "2026-11-01", [("test/registered/a/test_a.py", "TestA.test_x", "boom")]),
                _rec(2, "2026-11-12", [("test/registered/a/test_a.py", "TestA.test_x", "boom")]),
                _rec(3, "2026-11-05", [("test/registered/b/test_b.py", "test_y", "boom")]),
                _rec(4, "2026-11-09", [("test/registered/c/test_c.py", "test_z", "boom")])]
        state, asked, body = self._run(recs, now, ticks=2, updated_at="2026-11-12T09:00:00Z")
        self.assertEqual(asked, [ft.RUN_WINDOW_DAYS, 15])  # read once, the summary's days for the fixes too
        self.assertEqual(self.merged, ["2026-11-01", "2026-11-12"])  # then the days since the day before the last tick
        e = state["active"]["test/registered/a/test_a.py::TestA.test_x"]
        self.assertEqual((e["first_seen"], e["last_seen"], e["fail_runs"]), ("2026-11-01", "2026-11-12", ["1001", "1002"]))
        self.assertIn("PR Test (AMD) (shadow, from the CI ledger)", body)
        self.assertEqual(e["detail_url"], "https://github.com/b/r/issues/287#job-2")
        # Not in today's issue; a job of today's is linked with the analyses off too, to its block from the ledger.
        self.assertEqual(state["active"]["test/registered/b/test_b.py::test_y"]["detail_url"], "")
        # A job whose block the monitor renders only in its next run: the failure keeps the link it had.
        newer = [*recs, _rec(5, "2026-11-12", [("test/registered/a/test_a.py", "TestA.test_x", "boom")])]
        state, _, _ = self._run(newer, now, updated_at="2026-11-12T09:00:00Z", body=body, anchored=[1, 2, 3, 4])
        self.assertEqual(state["active"]["test/registered/a/test_a.py::TestA.test_x"]["detail_url"],
                         "https://github.com/b/r/issues/287#job-2")
        self._run(recs, now, ticks=2, updated_at="2026-11-09T22:00:00Z")  # no tick for three days
        self.assertEqual(self.merged, ["2026-11-01", "2026-11-09"])
        # Edited since (a comment, a hand edit): the newest run the state counted says when the last tick was.
        old = _state(_entry("a", "2026-11-01", "2026-11-08"),
                     _entry("c", "2026-11-02", "2026-11-03", test_file="registered/c/test_c.py", test_function="test_z"))
        old.update(runs={"1": ["2026-11-08T13:10:00Z", "rocm10"]}, source="ledger", exact=True)
        state, _, _ = self._run(recs, now, updated_at="2026-11-12T09:00:00Z", body=ft.render_body(WF, "x", old, SNAPSHOT, DAILY))
        self.assertEqual(self.merged, ["2026-11-09"])  # since Nov 7: Nov 9 and 12
        self.assertIn("registered/c/test_c.py::test_z", state["active"])  # history is adopted at the first run only

    def test_the_upstream_tracker_takes_the_ledgers_days_into_what_the_analyses_kept(self):
        from datetime import datetime, timezone
        import ledger
        now = datetime(2026, 11, 12, 10, 0, tzinfo=timezone.utc)
        recs = [_rec(1, "2026-11-05", [("test/registered/a/test_a.py", "TestA.test_x", "boom")]),
                _rec(2, "2026-11-12", [("test/registered/a/test_a.py", "TestA.test_x", "boom")]),
                _rec(3, "2026-11-12", [("test/registered/b/test_b.py", "test_y", "boom")])]
        kept = _state(_entry("registered/a/test_a", "2026-10-20", "2026-11-11", test_function="TestA.test_x", fail_runs=["900"]),
                      _entry("only_agent", "2026-11-01", "2026-11-12", test_file="test/x/only_agent.py"),
                      _entry("b", "2026-10-25", "2026-11-12", test_file="registered/b/test_b.py", test_function="test_y",
                             fix_pr="[#5](u)"))
        sent, asked = {"body": ft.render_body(WF, "x", kept, SNAPSHOT, DAILY)}, []

        def load_jobs(store, until, days):
            asked.append(days)
            return recs

        with patch.object(ledger, "GitHubStore") as store, patch.object(ledger, "load_jobs", side_effect=load_jobs), \
             patch.object(ft, "find_daily_issue", return_value=287), patch.object(ft, "ledger_fixes", return_value={}), \
             patch.object(ft, "find_or_create_tracker_issue", return_value=45847) as find, \
             patch.object(ft, "get_issue", side_effect=lambda t, r, n: {"body": sent["body"], "updated_at": "2026-11-12T09:00:00Z"}), \
             patch.object(ft, "scheduled_runs", return_value=[]), patch.object(ft, "collect_runs", return_value={}), \
             patch.object(ft, "update_issue_body", side_effect=lambda t, r, n, b: sent.update(token=t, repo=r, body=b)), \
             patch.object(ft, "get_issue_comments", return_value=[]):
            for _ in range(2):
                self.assertEqual(ft.update_ledger_trackers("t", "b/r", "w", now, upstream=True), {WF: 45847})
        self.assertEqual(asked, [ft.RUN_WINDOW_DAYS, 15])  # the first run from the ledger takes all its days
        self.assertEqual((sent["token"], sent["repo"]), ("t", ft.REPO))  # amd-bot's, as the analyses' tracker
        self.assertEqual((find.call_args.args[:2], find.call_args.kwargs), (("t", CFG), {"repo": ft.REPO, "label": ft.TRACKER_LABEL}))
        self.assertEqual(store.call_args.args, ("w", "b/r"))
        state = ft.load_state(sent["body"])
        self.assertEqual(state["source"], "ledger")
        e = state["active"]["test/registered/a/test_a.py::TestA.test_x"]
        self.assertEqual((e["first_seen"], e["last_seen"], e["fail_runs"]), ("2026-10-20", "2026-11-12", ["900", "1001", "1002"]))
        self.assertIn("test/x/only_agent.py::test_x", state["active"])  # what the analyses named stays, to go quiet
        b = state["active"]["test/registered/b/test_b.py::test_y"]  # the analyses' short path gave it its history
        self.assertEqual((b["first_seen"], b["fix_pr"], "registered/b/test_b.py::test_y" in state["active"]), ("2026-10-25", "[#5](u)", False))

    def test_no_daily_issue_yet_is_no_update(self):
        with patch.object(ft, "find_daily_issue", return_value=None), patch("ledger.GitHubStore"), \
             patch.object(ft, "update_issue_body") as write:
            self.assertEqual(ft.update_ledger_trackers("t", "b/r", "w"), {})
        write.assert_not_called()

    def test_a_failure_quiet_for_the_retention_is_back_as_ticks_would_have_had_it(self):
        from datetime import datetime, timezone
        now = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
        recs = [_rec(1, "2026-11-12", [("test/registered/a/test_a.py", "TestA.test_x", "boom")]),
                _rec(2, "2026-12-18", [("test/registered/a/test_a.py", "TestA.test_x", "boom")])]
        state, _, _ = self._run(recs, now)
        e = state["active"]["test/registered/a/test_a.py::TestA.test_x"]
        self.assertEqual((e["first_seen"], e["back_from"], e["fail_runs"]), ("2026-12-18", "2026-11-12", ["1002"]))

    def test_never_the_upstream_repo(self):
        for repo, write in ((ft.REPO, "w"), ("SGL-Project/SGLang", "w"), ("b/r", "")):  # repo names ignore case
            with self.subTest(repo=repo), self.assertRaises(ValueError):
                ft.update_ledger_trackers("t", repo, write)


class UpdateIssueBodySizeTest(unittest.TestCase):
    def test_oversized_body_is_refused_before_patch(self):
        body = "详" * (utils.GITHUB_ISSUE_BODY_MAX_BYTES // 3 + 1)
        with patch.object(utils.requests, "patch") as p:
            with self.assertRaises(ValueError):
                utils.update_issue_body("t", "o/r", 1, body)
        p.assert_not_called()

    def test_body_at_the_limit_is_sent(self):
        with patch.object(utils.requests, "patch", return_value=_resp({})) as p:
            utils.update_issue_body("t", "o/r", 1, "a" * utils.GITHUB_ISSUE_BODY_MAX_BYTES)
        p.assert_called_once()


if __name__ == "__main__":
    unittest.main()
