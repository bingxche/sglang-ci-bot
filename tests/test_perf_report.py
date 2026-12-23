import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import perf_report as pr  # noqa: E402

OPTIONS = {
    "models": [
        {"name": "Ergo", "dbKeys": ["ergo"], "category": "default", "compareSlug": "amazon-ergo",
         "deprecatedScenarios": ["1k/1k"], "engines": []},
        {"name": "Kimi-K3.1-Pro", "dbKeys": ["kimik3.1"], "category": "default", "compareSlug": "kimi-k31-pro",
         "deprecatedScenarios": [], "engines": [{"id": "sglang"}, {"id": "vllm"}, {"id": "csplash"}]},
        {"name": "Kimi-K3", "dbKeys": ["kimik3"], "category": "deprecated", "compareSlug": "kimi-k3"},
        {"name": "Muse-Spark-Open", "dbKeys": ["musespark"], "category": "default", "compareSlug": "muse-spark-open",
         "deprecatedScenarios": [], "engines": []},
        {"name": "gpt-oss-120b", "dbKeys": ["gptoss120b"], "category": "default", "compareSlug": "gptoss-120b"},
    ],
    "hardware": [{"key": "mi355x", "label": "MI355X"}, {"key": "b200", "label": "B200"}, {"key": "b300", "label": "B300"}],
    "frameworks": [{"key": "sglang", "label": "SGLang"}, {"key": "vllm", "label": "vLLM"}],
    "scenarios": [{"key": "agentic-traces", "label": "Agentic"}, {"key": "8k/1k", "label": "8K / 1K"}],
}
LABELS = pr.labels_of(OPTIONS)
MUSE = OPTIONS["models"][3]
KIMI = OPTIONS["models"][1]


def row(rid, hw="mi355x", fw="sglang", x=100.0, y=1000.0, conc=8, model="musespark", scenario="agentic-traces",
        precision="fp4", spec="draft_model", disagg=False, multinode=False, run="r1", day="2026-12-18",
        image="lmsysorg/sglang:v1@sha256:abc", headline=True):
    r = {"id": str(rid), "hardware": hw, "framework": fw, "model": model, "precision": precision,
         "spec_method": spec, "disagg": disagg, "is_multinode": multinode, "scenario": scenario, "conc": conc,
         "image": image, "github_run_id": run, "run_url": f"https://github.com/SemiAnalysisAI/InferenceX/actions/runs/{run}",
         "curve_date": day, "metrics": {"tput_per_gpu": y, "median_intvty": x * 2}}
    if headline:
        r["headline"] = {"stat": "p90", "intvty": x}
    return r


def curve(gpu, points, model="Muse-Spark-Open", fw="sglang", spec="draft_model", precision="fp4"):
    return {"model": model, "scenario": "agentic-traces", "precision": precision, "framework": fw, "spec": spec,
            "gpu": gpu, "points": [[x, y, None, f"{gpu}-{i}-{x}-{y}", "r1"] for i, (x, y) in enumerate(points)],
            "releases": ["musespark"], "images": ["sglang:v1"], "runs": {}, "date": "2026-12-18"}


class TestModels(unittest.TestCase):
    def test_current_models_of_the_tracked_families_in_family_order(self):
        names = [m["name"] for m in pr.tracked_models(OPTIONS)]
        self.assertEqual(names, ["Muse-Spark-Open", "Ergo", "Kimi-K3.1-Pro"])  # no deprecated, no gpt-oss

    def test_family_is_kept(self):
        self.assertEqual(pr.tracked_models(OPTIONS)[0]["family"], "Muse")


class TestCurves(unittest.TestCase):
    def test_only_tracked_gpus_frameworks_and_aggregated_serving(self):
        rows = [row(1), row(2, hw="gb300"), row(3, fw="tokenspeed"), row(4, disagg=True), row(7, hw="b300", disagg=True),
                row(5, hw="b200", multinode=True), row(6, scenario="1k/1k")]
        model = {**MUSE, "deprecatedScenarios": ["1k/1k"]}
        curves = pr.build_curves(model, rows)
        self.assertEqual(sorted(curves), ["Muse-Spark-Open|agentic-traces|fp4|sglang|draft_model|b200",
                                          "Muse-Spark-Open|agentic-traces|fp4|sglang|draft_model|mi355x"])
        mi355x = curves["Muse-Spark-Open|agentic-traces|fp4|sglang|draft_model|mi355x"]
        self.assertEqual([p[3] for p in mi355x["points"]], ["1"])  # not the disaggregated row 4

    def test_points_use_the_headline_interactivity_else_the_median(self):
        c = pr.build_curves(MUSE, [row(1, x=120, y=900), row(2, x=50, y=2000, headline=False)])
        pts = next(iter(c.values()))["points"]
        self.assertEqual([(p[0], p[1], p[3]) for p in pts], [(100.0, 2000.0, "2"), (120.0, 900.0, "1")])

    def test_rows_without_numbers_are_skipped(self):
        bad = row(1)
        bad["metrics"] = {"tput_per_gpu": None}
        bad.pop("headline")
        self.assertEqual(pr.build_curves(MUSE, [bad]), {})

    def test_a_curve_keeps_its_images_runs_and_newest_date(self):
        c = pr.build_curves(MUSE, [row(1, run="r1", day="2026-12-14"),
                                   row(2, run="r2", day="2026-12-19", image="lmsysorg/sglang:v2@sha256:def")])
        c = next(iter(c.values()))
        self.assertEqual(c["releases"], ["musespark"])
        self.assertEqual(c["images"], ["sglang:v1", "sglang:v2"])
        self.assertEqual(sorted(c["runs"]), ["r1", "r2"])
        self.assertEqual(c["date"], "2026-12-19")

    def test_a_curve_is_its_newest_release_as_on_inferencexs_chart(self):
        glm = {"name": "GLM-5.2", "dbKeys": ["glm5.2", "glm5.3"]}
        # GLM-5.2 FP8 on MI355X, 2026-12-21: the 12-04 glm5.2 curve is drawn, not the 12-01 glm5.3 one.
        c = pr.build_curves(glm, [row(1, model="glm5.3", day="2026-12-01"), row(2, model="glm5.2", day="2026-12-04"),
                                  row(3, model="glm5.2", day="2026-12-04", x=50)])
        c = next(iter(c.values()))
        self.assertEqual((c["releases"], sorted(p[3] for p in c["points"])), (["glm5.2"], ["2", "3"]))
        # Curves of the same day: the later release.
        c = pr.build_curves(glm, [row(1, model="glm5.3", day="2026-12-04"), row(2, model="glm5.2", day="2026-12-04")])
        self.assertEqual(next(iter(c.values()))["releases"], ["glm5.3"])

    def test_spec_methods_are_separate_curves(self):
        c = pr.build_curves(KIMI, [row(1, fw="vllm", spec="mtp"), row(2, fw="vllm", spec="draft_model")])
        self.assertEqual(len(c), 2)


class TestRatio(unittest.TestCase):
    def test_frontier_drops_dominated_points(self):
        self.assertEqual(pr.frontier([[10, 100], [20, 80], [15, 70], [30, 10], [5, 90]]),
                         [(10, 100), (20, 80), (30, 10)])

    def test_same_curve_is_one(self):
        pts = [[10, 100], [20, 80], [30, 10]]
        self.assertAlmostEqual(pr.ratio(pts, pts)["ratio"], 1.0)

    def test_scaled_curve(self):
        a = [[10, 100], [20, 80], [30, 10]]
        b = [[x, y * 1.1] for x, y in a]
        r = pr.ratio(b, a)
        self.assertAlmostEqual(r["ratio"], 1.1)
        self.assertEqual((r["lo"], r["hi"]), (10, 30))

    def test_only_the_overlap_counts(self):
        a = [[10, 200], [20, 100]]
        b = [[15, 300], [40, 150]]
        r = pr.ratio(b, a)
        self.assertEqual((r["lo"], r["hi"]), (15, 20))
        # At 15: 300/150; at 20: 288/100.
        self.assertTrue(2.0 < r["ratio"] < 2.88)

    def test_disjoint_curves_have_no_ratio(self):
        self.assertIsNone(pr.ratio([[10, 1], [20, 1]], [[30, 1], [40, 1]]))
        self.assertIsNone(pr.ratio([], [[30, 1]]))


class TestChanges(unittest.TestCase):
    def test_new_updated_and_gone(self):
        old = {"a": curve("mi355x", [(10, 100), (20, 50)]), "b": curve("b200", [(10, 80)]),
               "c": curve("b300", [(10, 70)]), "d": {**curve("b300", [(10, 70)]), "model": "Kimi-K3"}}
        new = {"a": curve("mi355x", [(10, 110), (20, 55)]), "b": old["b"], "e": curve("b300", [(12, 75)])}
        found = {c["key"]: c for c in pr.changes(old, new, {"Muse-Spark-Open"})}
        self.assertEqual(sorted(found), ["a", "c", "d", "e"])
        self.assertEqual(found["a"]["kind"], "updated")
        self.assertAlmostEqual(found["a"]["delta"]["ratio"], 1.1)
        self.assertEqual((found["c"]["kind"], found["c"]["untracked"]), ("gone", False))
        self.assertEqual((found["d"]["kind"], found["d"]["untracked"]), ("gone", True))
        self.assertEqual(found["e"]["kind"], "new")

    def test_a_row_revised_in_place_is_a_change(self):
        old = {"a": curve("mi355x", [(10, 100), (20, 50)])}
        new = {"a": {**old["a"], "points": [[p[0], p[1] * 1.2, *p[2:]] for p in old["a"]["points"]]}}
        (found,) = pr.changes(old, new, {"Muse-Spark-Open"})
        self.assertEqual(found["kind"], "updated")
        self.assertAlmostEqual(found["delta"]["ratio"], 1.2)
        self.assertEqual(pr._runs(found, {}), "InferenceX revised these points in place")

    def test_versus_compares_mi355x_with_each_nvidia_gpu_of_the_group(self):
        curves = {"a": curve("mi355x", [(10, 120), (20, 60)]), "b": curve("b200", [(10, 100), (20, 50)]),
                  "c": curve("b300", [(10, 100)], fw="vllm"), "d": curve("b300", [(10, 100)], spec="mtp")}
        vs = pr.versus(curves)
        self.assertEqual(list(vs), [("Muse-Spark-Open", "agentic-traces", "fp4", "sglang", "draft_model")])
        cells = vs[("Muse-Spark-Open", "agentic-traces", "fp4", "sglang", "draft_model")]
        self.assertAlmostEqual(cells["b200"]["ratio"], 1.2)
        self.assertEqual(cells["b200"]["releases"], ("musespark", "musespark"))
        self.assertIsNone(cells["b300"])  # B300's curves are another framework and another method

    def test_versus_names_the_releases_when_the_gpus_ran_different_ones(self):
        curves = {"a": {**curve("mi355x", [(10, 120)]), "releases": ["glm5.3"]},
                  "b": {**curve("b200", [(10, 100)]), "releases": ["glm5.2"]}}
        cell = next(iter(pr.versus(curves).values()))["b200"]
        self.assertEqual(cell["releases"], ("glm5.3", "glm5.2"))


class TestCharts(unittest.TestCase):
    def curves(self, fw="sglang", model="Muse-Spark-Open"):
        return {k: {**curve(g, [(10, 100)], fw=fw), "model": model}
                for k, g in (("x", "b300"), ("y", "mi355x"), ("z", "b200"))}

    def test_one_chart_per_group_with_mi355x_amd_first(self):
        charts = pr.plan_charts([MUSE], self.curves())
        self.assertEqual(len(charts), 1)
        ch = charts[0]
        self.assertEqual(ch["active"], ["mi355x_sglang", "b200_sglang", "b300_sglang"])
        self.assertIn("i_active=mi355x_sglang,b200_sglang,b300_sglang", ch["url"])
        self.assertIn("i_seq=agentic-traces", ch["url"])
        self.assertIn("i_prec=fp4", ch["url"])
        self.assertIn("i_metric=y_tpPerGpu", ch["url"])
        self.assertIn("i_xmode=interactivity", ch["url"])
        self.assertTrue(ch["url"].startswith(pr.INFERENCEX_PAGES + "muse-spark-open?"))
        self.assertNotIn("g_engine", ch["url"])
        self.assertRegex(ch["path"], r"^images/[0-9a-f]{16}\.png$")

    def test_no_chart_without_mi355x(self):
        curves = {"x": curve("b200", [(10, 100)])}
        self.assertEqual(pr.plan_charts([MUSE], curves), [])

    def test_a_model_with_engines_gets_the_frameworks_engine(self):
        ch = pr.plan_charts([KIMI], self.curves(fw="vllm", model="Kimi-K3.1-Pro"))[0]
        self.assertIn("g_engine=vllm", ch["url"])

    def test_the_image_path_changes_with_what_the_chart_draws_only(self):
        a = pr.plan_charts([MUSE], self.curves())[0]["path"]
        self.assertEqual(pr.plan_charts([MUSE], self.curves())[0]["path"], a)
        changed = self.curves()
        changed["x"] = {**changed["x"], "points": [[11, 100, None, "new-id", "r2"]]}
        self.assertNotEqual(pr.plan_charts([MUSE], changed)[0]["path"], a)
        # A row InferenceX revised in place (same id, other numbers) is another chart too.
        revised = self.curves()
        p = revised["x"]["points"][0]
        revised["x"] = {**revised["x"], "points": [[p[0], p[1] * 1.1, p[2], p[3], p[4]]]}
        self.assertNotEqual(pr.plan_charts([MUSE], revised)[0]["path"], a)

    def test_a_new_look_takes_every_chart_again(self):
        a = pr.plan_charts([MUSE], self.curves())[0]["path"]
        with mock.patch("perf_report.HIDE_CSS", pr.HIDE_CSS + " .x { display: none }"):
            self.assertNotEqual(pr.plan_charts([MUSE], self.curves())[0]["path"], a)

    def test_the_screenshot_leaves_out_what_inferencexs_download_does(self):
        self.assertIn('[data-testid="chart-figure"] .no-export', pr.HIDE_CSS)

    def test_the_image_path_changes_with_the_url(self):
        curves = self.curves(fw="vllm", model="Kimi-K3.1-Pro")
        with_engine = pr.plan_charts([KIMI], curves)[0]
        without = pr.plan_charts([{**KIMI, "engines": []}], curves)[0]
        self.assertNotEqual(with_engine["url"], without["url"])
        self.assertNotEqual(with_engine["path"], without["path"])

    def test_sglang_and_vllm_get_a_chart_each(self):
        curves = {**{f"s{k}": v for k, v in self.curves().items()},
                  **{f"v{k}": v for k, v in self.curves(fw="vllm").items() if v["gpu"] != "b300"}}
        charts = pr.plan_charts([MUSE], curves)
        self.assertEqual([ch["active"] for ch in charts],
                         [["mi355x_sglang", "b200_sglang", "b300_sglang"], ["mi355x_vllm", "b200_vllm"]])
        self.assertNotEqual(charts[0]["path"], charts[1]["path"])

    def test_a_model_without_a_page_gets_no_chart(self):
        self.assertEqual(pr.plan_charts([{**MUSE, "compareSlug": ""}], self.curves()), [])


class TestCheckPage(unittest.TestCase):
    CHART = {"active": ["mi355x_sglang", "b200_sglang"], "precision": "fp4"}
    PREC = LABELS["precision"]

    def state(self, **kw):
        # As InferenceX's page reads (2026-12-21).
        s = {"checked": ["b200_sglang", "mi355x_sglang"], "conflict": False,
             "title": "Muse Spark 1.3/Open 816B Agentic Token Throughput per Chip vs. P90 Interactivity",
             "text": "Agentic ... P90 Interactivity (tok/s/user) ... MI355X FP4 (SGLang)"}
        s.update(kw)
        return s

    def test_the_chart_asked_for_passes(self):
        self.assertIsNone(pr.check_page(self.state(), self.CHART, "Agentic", self.PREC))

    def test_anything_else_fails(self):
        cases = [None, self.state(conflict=True), self.state(checked=["mi355x_sglang", "b200_sglang", "gb300_sglang"]),
                 self.state(checked=["b200_sglang"]), self.state(checked=["mi355x_sglang"]),
                 self.state(title="Muse Total Tokens per $1 TCO"),
                 self.state(title="Muse Agentic Output Token Throughput per Chip vs. P90 Interactivity"),
                 self.state(title="Muse Agentic Input Token Throughput per Chip vs. P90 Interactivity"),
                 self.state(title="Muse Agentic Token Throughput per All in Utility MW vs. P90 Interactivity"),
                 self.state(text="Agentic P90 End-to-end Latency (s)"),
                 self.state(text="Agentic Interactivity (tok/s/user) MI355X FP8 (SGLang)"),
                 self.state(text="Agentic Interactivity (tok/s/user) MI355X FP4+FP8 (SGLang)")]
        for s in cases:
            self.assertIsNotNone(pr.check_page(s, self.CHART, "Agentic", self.PREC), s)
        self.assertIsNotNone(pr.check_page(self.state(), self.CHART, "8K / 1K", self.PREC))

    def test_a_mixed_precision_chart_is_not_taken_for_its_parts(self):
        chart = {**self.CHART, "precision": "fp4fp8"}
        ok = self.state(text="Agentic Interactivity (tok/s/user) MI355X FP4+FP8 (SGLang) B200 FP4+FP8 (SGLang)")
        self.assertIsNone(pr.check_page(ok, chart, "Agentic", self.PREC))
        mixed = self.state(text="Agentic Interactivity (tok/s/user) MI355X FP4+FP8 (SGLang) B200 FP8 (SGLang)")
        self.assertIsNotNone(pr.check_page(mixed, chart, "Agentic", self.PREC))


class TestChangelog(unittest.TestCase):
    def test_english_name(self):
        name = ("Run Sweep - [AMD] MI355X vLLM Ergo AgentX: image ergo-92248b2d, no DBO / "
                "[AMD] MI355X vLLM Ergo AgentX：镜像 ergo-92248b2d，关闭 DBO")
        self.assertEqual(pr.english(name), "[AMD] MI355X vLLM Ergo AgentX: image ergo-92248b2d, no DBO")
        self.assertEqual(pr.english("A / B"), "A / B")


class TestInferenceXGet(unittest.TestCase):
    def test_server_errors_are_retried_and_client_errors_are_not(self):
        ok = mock.Mock(status_code=200, json=lambda: {"a": 1})
        with mock.patch("perf_report.requests.get", side_effect=[mock.Mock(status_code=502), ok]) as get, \
                mock.patch("perf_report.time.sleep"):
            self.assertEqual(pr.infx_get("x"), {"a": 1})
        self.assertEqual(get.call_count, 2)
        with mock.patch("perf_report.requests.get", return_value=mock.Mock(status_code=404)) as get, \
                mock.patch("perf_report.time.sleep"):
            with self.assertRaises(pr.InferenceXError):
                pr.infx_get("x")
        self.assertEqual(get.call_count, 1)

    def test_an_answer_that_is_not_rows_is_no_answer(self):
        with mock.patch("perf_report.infx_get", return_value={"error": "x"}):
            with self.assertRaises(pr.InferenceXError):
                pr.benchmark_rows(MUSE)


class TestSnapshots(unittest.TestCase):
    def test_a_rerun_compares_with_the_day_before(self):
        state = {"snapshots": [{"date": "2026-12-19"}, {"date": "2026-12-20"}, {"date": "2026-12-21"}]}
        self.assertEqual(pr.baseline_of(state, date(2026, 12, 21))["date"], "2026-12-20")
        self.assertIsNone(pr.baseline_of({"snapshots": []}, date(2026, 12, 21)))

    def test_a_day_has_one_snapshot_and_old_ones_go(self):
        state = {"snapshots": [{"date": f"2026-12-{d}"} for d in (18, 19, 20)]}
        state = pr.with_snapshot(state, {"date": "2026-12-21", "n": 1})
        state = pr.with_snapshot(state, {"date": "2026-12-21", "n": 2})
        self.assertEqual([s["date"] for s in state["snapshots"]], ["2026-12-19", "2026-12-20", "2026-12-21"])
        self.assertEqual(state["snapshots"][-1]["n"], 2)


class FakeInferenceX:
    """InferenceX's API with a set of rows per model now, and other ones as of a date."""

    def __init__(self, rows, as_of=None, fail=(), odd=()):
        self.rows, self.as_of, self.fail, self.odd, self.calls = rows, as_of or {}, set(fail), set(odd), []

    def __call__(self, path, params=None):
        self.calls.append((path, params))
        if path == "views/options":
            return OPTIONS
        if path == "workflow-changelogs":
            return {"dates": [{"runs": [{"github_run_id": "r2", "name": "Run Sweep - MI355X retune / 中文",
                                         "html_url": "https://github.com/SemiAnalysisAI/InferenceX/actions/runs/r2"}]}]}
        if path == "benchmarks":
            if params["model"] in self.fail:
                raise pr.InferenceXError("down")
            if params["model"] in self.odd:
                return {"rows": []}
            if "date" in params:
                return self.as_of.get(params["model"], [])
            return self.rows.get(params["model"], [])
        raise AssertionError(path)


def shots(charts, labels):
    return {ch["path"]: {"png": b"PNG" + ch["path"].encode()} for ch in charts}


class TestRun(unittest.TestCase):
    YESTERDAY = {"Muse-Spark-Open": [row(1, x=10, y=100), row(2, x=20, y=50),
                                     row(3, hw="b200", x=10, y=90), row(4, hw="b200", x=20, y=40)]}
    TODAY = {"Muse-Spark-Open": [row(5, x=10, y=110, run="r2"), row(6, x=20, y=55, run="r2"),
                                 row(3, hw="b200", x=10, y=90), row(4, hw="b200", x=20, y=40)]}

    def go(self, store, day, rows, as_of=None, fail=(), odd=(), past=False):
        fake = FakeInferenceX(rows, as_of, fail, odd)
        with mock.patch("perf_report.infx_get", fake), \
                mock.patch("perf_report.take_screenshots", side_effect=shots) as shot:
            out = pr.run(store, day, publish=lambda body: 7, as_of=past)
        return out, shot, fake

    def test_first_report_compares_with_inferencex_as_of_yesterday(self):
        with tempfile.TemporaryDirectory() as d:
            store = pr.LocalReportStore(d)
            out, shot, fake = self.go(store, date(2026, 12, 21), self.TODAY, as_of=self.YESTERDAY)
            self.assertIn(("benchmarks", {"model": "Muse-Spark-Open", "date": "2026-12-20"}), fake.calls)
            self.assertIn("InferenceX as of 2026-12-20 (first report)", out["body"])
            self.assertIn("▲ +10.0%", out["body"])
            self.assertIn("[MI355X retune](https://github.com/SemiAnalysisAI/InferenceX/actions/runs/r2)", out["body"])
            self.assertIn("**1.28×** · 10–20 (was 1.16×)", out["body"])  # 110/90 to 55/40, geometric mean
            state, _ = store.get(pr.STATE_FILE)
            self.assertEqual([s["date"] for s in state["snapshots"]], ["2026-12-21"])
            self.assertEqual(state["snapshots"][0]["issue"], 7)
            self.assertEqual(shot.call_count, 1)
            self.assertEqual(len(list(Path(d, "images").iterdir())), 1)
            self.assertEqual((out["errors"], out["tried"]), ({}, 1))

    def test_next_day_compares_with_the_last_report_and_reuses_unchanged_charts(self):
        with tempfile.TemporaryDirectory() as d:
            store = pr.LocalReportStore(d)
            self.go(store, date(2026, 12, 21), self.TODAY, as_of=self.YESTERDAY)
            out, shot, fake = self.go(store, date(2026, 12, 22), self.TODAY)
            self.assertFalse(any(p and "date" in p for _, p in fake.calls))
            self.assertIn("No tracked curve changed since 2026-12-21.", out["body"])
            shot.assert_not_called()
            self.assertIn(Path(d).resolve().as_uri(), out["body"])
            # A re-run of the day compares with the same baseline and writes the same report.
            again, _, _ = self.go(store, date(2026, 12, 22), self.TODAY)
            self.assertEqual(again["body"], out["body"])
            state, _ = store.get(pr.STATE_FILE)
            self.assertEqual([s["date"] for s in state["snapshots"]], ["2026-12-21", "2026-12-22"])

    def test_a_model_inferencex_did_not_answer_for_keeps_its_curves(self):
        with tempfile.TemporaryDirectory() as d:
            store = pr.LocalReportStore(d)
            self.go(store, date(2026, 12, 21), self.TODAY, as_of=self.YESTERDAY)
            rows = {**self.TODAY, "Ergo": [row(9, fw="vllm", model="ergo")]}
            out, _, _ = self.go(store, date(2026, 12, 22), rows, fail={"Muse-Spark-Open"})
            self.assertIn("InferenceX did not answer for Muse-Spark-Open", out["body"])
            self.assertNotIn("No longer in the report", out["body"])
            state, _ = store.get(pr.STATE_FILE)
            keys = state["snapshots"][-1]["curves"]
            self.assertTrue(any(k.startswith("Muse-Spark-Open|") for k in keys))
            # An answer that is not rows counts as no answer, not as no curves.
            out, _, _ = self.go(store, date(2026, 12, 23), rows, odd={"Muse-Spark-Open"})
            self.assertIn("InferenceX did not answer for Muse-Spark-Open", out["body"])
            self.assertNotIn("No longer in the report", out["body"])

    def test_no_answer_at_all_fails_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            store = pr.LocalReportStore(d)
            with self.assertRaises(pr.InferenceXError):
                self.go(store, date(2026, 12, 21), self.TODAY, fail={"Muse-Spark-Open", "Ergo", "Kimi-K3.1-Pro"})
            self.assertFalse(Path(d, pr.STATE_FILE).exists())

    def test_a_failed_screenshot_is_reported_and_taken_again_next_time(self):
        with tempfile.TemporaryDirectory() as d:
            store = pr.LocalReportStore(d)
            fake = FakeInferenceX(self.TODAY, self.YESTERDAY)
            with mock.patch("perf_report.infx_get", fake), \
                    mock.patch("perf_report.take_screenshots", return_value={}):
                out = pr.run(store, date(2026, 12, 21))
            self.assertIn("No screenshot: not taken.", out["body"])
            self.assertIn("1 of 1 charts have no screenshot", out["body"])
            self.assertEqual((len(out["errors"]), out["tried"]), (1, 1))
            _, shot, _ = self.go(store, date(2026, 12, 22), self.TODAY)
            self.assertEqual(shot.call_count, 1)

    def test_no_browser_still_posts_the_report(self):
        with tempfile.TemporaryDirectory() as d:
            store, posted = pr.LocalReportStore(d), []
            fake = FakeInferenceX(self.TODAY, self.YESTERDAY)
            with mock.patch("perf_report.infx_get", fake), \
                    mock.patch("perf_report.take_screenshots", side_effect=RuntimeError("no chromium")):
                out = pr.run(store, date(2026, 12, 21), publish=lambda body: posted.append(body) or 7)
            self.assertEqual(len(posted), 1)
            self.assertIn("No screenshot: RuntimeError: no chromium.", out["body"])
            self.assertEqual((list(out["errors"].values()), out["tried"]), (["RuntimeError: no chromium"], 1))
            self.assertTrue(Path(d, pr.STATE_FILE).exists())

    def test_a_past_day_reads_inferencex_as_of_it_and_keeps_later_snapshots(self):
        with tempfile.TemporaryDirectory() as d:
            store = pr.LocalReportStore(d)
            self.go(store, date(2026, 12, 21), self.TODAY, as_of=self.YESTERDAY)
            later, _ = store.get(pr.STATE_FILE)
            # 12-20 again, after 12-21's report: InferenceX as it was then, no screenshot of today's chart.
            out, shot, fake = self.go(store, date(2026, 12, 20), self.TODAY, as_of=self.YESTERDAY, past=True)
            self.assertIn(("benchmarks", {"model": "Muse-Spark-Open", "date": "2026-12-20"}), fake.calls)
            self.assertNotIn(("benchmarks", {"model": "Muse-Spark-Open"}), fake.calls)
            shot.assert_not_called()
            self.assertIn("No screenshot: InferenceX's chart shows its curves now, not as of 2026-12-20.", out["body"])
            self.assertEqual((out["errors"], out["tried"]), ({}, 0))
            self.assertEqual(store.get(pr.STATE_FILE)[0], later)  # 12-21's baseline is not rewritten

    def test_a_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            store = pr.LocalReportStore(d)
            fake = FakeInferenceX(self.TODAY, self.YESTERDAY)
            with mock.patch("perf_report.infx_get", fake), mock.patch("perf_report.take_screenshots") as shot:
                out = pr.run(store, date(2026, 12, 21), write=False)
            shot.assert_not_called()  # nothing would keep it
            self.assertFalse(any(Path(d).iterdir()))
            self.assertIsNone(out["issue"])
            self.assertEqual((out["errors"], out["tried"]), ({}, 0))

    def test_a_dry_run_with_out_keeps_the_report_and_screenshots_there(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as o:
            store = pr.LocalReportStore(d)
            fake = FakeInferenceX(self.TODAY, self.YESTERDAY)
            with mock.patch("perf_report.infx_get", fake), mock.patch("perf_report.take_screenshots", side_effect=shots) as shot:
                out = pr.run(store, date(2026, 12, 21), write=False, out_dir=Path(o))
            self.assertEqual((shot.call_count, out["tried"], out["errors"]), (1, 1, {}))
            (png,) = Path(o, "images").iterdir()
            self.assertTrue(png.read_bytes().startswith(b"PNG"))
            self.assertIn(png.resolve().as_uri(), out["body"])
            self.assertEqual(Path(o, "report.md").read_text(encoding="utf-8"), out["body"])
            self.assertFalse(any(Path(d).iterdir()))

    def test_a_rerun_of_the_day_saves_what_it_read(self):
        with tempfile.TemporaryDirectory() as d:
            store = pr.LocalReportStore(d)
            self.go(store, date(2026, 12, 21), self.YESTERDAY, as_of=self.YESTERDAY)
            self.go(store, date(2026, 12, 21), self.TODAY, as_of=self.YESTERDAY)
            (snap,) = store.get(pr.STATE_FILE)[0]["snapshots"]
            ids = sorted(p[3] for c in snap["curves"].values() for p in c["points"])
            self.assertEqual(ids, ["3", "4", "5", "6"])


class TestScreenshots(unittest.TestCase):
    def test_a_page_that_fails_costs_only_its_chart(self):
        charts = [{"path": f"images/{i}.png", "url": f"u{i}", "active": ["mi355x_sglang"], "precision": "fp4",
                   "scenario": "agentic-traces"} for i in (1, 2)]
        page = mock.Mock()
        page.evaluate.return_value = {"checked": ["mi355x_sglang"], "conflict": False,
                                      "title": "M Agentic Token Throughput per Chip vs. P90 Interactivity",
                                      "text": "Agentic Interactivity (tok/s/user) MI355X FP4 (SGLang)"}
        page.locator.return_value.first.screenshot.return_value = b"PNG"
        ctx = mock.Mock()
        ctx.new_page.side_effect = [RuntimeError("renderer crashed"), page]
        pw = mock.MagicMock()
        pw.__enter__.return_value.chromium.launch.return_value.new_context.return_value = ctx
        api = mock.Mock(sync_playwright=lambda: pw)
        with mock.patch.dict(sys.modules, {"playwright": mock.Mock(sync_api=api), "playwright.sync_api": api}), \
                mock.patch("perf_report.compress_png", side_effect=lambda b: b):
            out = pr.take_screenshots(charts, LABELS)
        self.assertEqual(out["images/1.png"], {"error": "RuntimeError: renderer crashed"})
        self.assertEqual(out["images/2.png"], {"png": b"PNG"})
        page.close.assert_called_once()


class TestRender(unittest.TestCase):
    def body(self, vs, vs_before, curves=None, models=None):
        data = {"labels": LABELS, "models": models or [MUSE], "unread": [], "curves": curves or {}}
        return pr.render_report(date(2026, 12, 21), data, {"date": "2026-12-20", "curves": {}}, [], vs, vs_before,
                                [], {}, {})

    def test_was_only_when_the_shown_ratio_changed(self):
        g = ("Muse-Spark-Open", "agentic-traces", "fp4", "sglang", "draft_model")
        cell = {"ratio": 1.2349, "lo": 10, "hi": 20}
        self.assertNotIn("was", self.body({g: {"b200": cell, "b300": None}},
                                          {g: {"b200": {**cell, "ratio": 1.2251}}}).split("## Charts")[0].split("|---|")[-1])
        self.assertIn("(was 1.21×)", self.body({g: {"b200": cell, "b300": None}}, {g: {"b200": {**cell, "ratio": 1.21}}}))

    def test_releases_are_named_for_a_model_of_several_only(self):
        glm = {"name": "GLM-5.2", "dbKeys": ["glm5.2", "glm5.3"], "compareSlug": "glm-52"}
        g = ("GLM-5.2", "agentic-traces", "fp4", "sglang", "mtp")
        c = {**curve("mi355x", [(10, 100)], model="GLM-5.2", spec="mtp"), "releases": ["glm5.3"]}
        m = curve("mi355x", [(10, 100)])
        body = self.body({g: {"b200": {"ratio": 0.9, "lo": 10, "hi": 20, "releases": ("glm5.3", "glm5.2")},
                              "b300": {"ratio": 0.8, "lo": 10, "hi": 20, "releases": ("glm5.3", "glm5.3")}}},
                         {g: {"b200": {"ratio": 0.95, "lo": 10, "hi": 20, "releases": ("glm5.2", "glm5.2")},
                              "b300": {"ratio": 0.7, "lo": 10, "hi": 20, "releases": ("glm5.3", "glm5.3")}}},
                         curves={"k": c, "m": m}, models=[glm, MUSE])
        self.assertIn("| GLM-5.2 (glm5.3) | Agentic FP4 | SGLang (MTP) "
                      "| **0.90×** · 10–20 · B200 glm5.2 (was 0.95×, glm5.2 vs glm5.2) "
                      "| **0.80×** · 10–20 (was 0.70×) |", body)
        self.assertIn("| GLM-5.2 (glm5.3) | Agentic FP4 | MI355X SGLang (MTP) |", body)  # every curve
        self.assertIn("| Muse-Spark-Open | Agentic FP4 | MI355X SGLang (draft model) |", body)

    def test_a_past_day_without_a_saved_report_before_it_is_not_called_the_first(self):
        data = {"labels": LABELS, "models": [MUSE], "unread": [], "curves": {}}
        base = {"date": "2026-12-17", "curves": {}, "source": "inferencex"}
        first = pr.render_report(date(2026, 12, 18), data, {**base, "first": True}, [], {}, {}, [], {}, {})
        self.assertIn("Changes since InferenceX as of 2026-12-17 (first report).", first)
        later = pr.render_report(date(2026, 12, 18), data, {**base, "first": False}, [], {}, {}, [], {}, {})
        self.assertIn("Changes since InferenceX as of 2026-12-17 (no saved report before 2026-12-18).", later)


class TestMain(unittest.TestCase):
    def main(self, argv, result=None, today=date(2026, 12, 21)):
        result = result or {"body": "report\n", "issue": None, "errors": {}, "charts": 1, "tried": 0}

        class Now:
            @staticmethod
            def now(tz=None):
                return mock.Mock(date=lambda: today)
        with mock.patch.object(sys, "argv", ["perf_report.py", *argv]), \
                mock.patch.dict("os.environ", {"PERF_REPORT_TOKEN": "t"}), \
                mock.patch("perf_report.datetime", Now), \
                mock.patch("perf_report.run", return_value=result) as run, \
                mock.patch.object(pr.GitHubReportStore, "ensure_branch") as ensure, \
                mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            return pr.main(), run, ensure

    def test_a_dry_run_writes_nothing_and_passes(self):
        rc, run, ensure = self.main(["--dry-run"])
        self.assertEqual(rc, 0)
        ensure.assert_not_called()
        self.assertEqual((run.call_args.kwargs["write"], run.call_args.kwargs["publish"]), (False, None))
        self.assertFalse(run.call_args.kwargs["as_of"])

    def test_the_daily_run_starts_the_branch_and_posts(self):
        rc, run, ensure = self.main([], {"body": "", "issue": 3, "errors": {}, "charts": 1, "tried": 1})
        self.assertEqual(rc, 0)
        ensure.assert_called_once_with(readme=pr.BRANCH_README)
        self.assertTrue(run.call_args.kwargs["write"] and run.call_args.kwargs["publish"])

    def test_every_screenshot_failing_fails_the_job_after_posting(self):
        failed = {"body": "", "issue": 3, "errors": {"images/a.png": "x", "images/b.png": "y"}, "charts": 3, "tried": 2}
        self.assertEqual(self.main([], failed)[0], 1)
        some = {**failed, "errors": {"images/a.png": "x"}}
        self.assertEqual(self.main([], some)[0], 0)

    def test_local_and_dry_run_do_not_go_together(self):
        with self.assertRaises(SystemExit):
            self.main(["--local", "d", "--dry-run"])

    def test_a_past_day_is_read_as_of_it_and_a_future_one_refused(self):
        rc, run, _ = self.main(["--dry-run", "--date", "2026-12-15"])
        self.assertEqual((rc, run.call_args.args[1], run.call_args.kwargs["as_of"]), (0, date(2026, 12, 15), True))
        rc, run, _ = self.main(["--date", "2026-12-22"])
        self.assertEqual(rc, 1)
        run.assert_not_called()


class TestPublish(unittest.TestCase):
    def test_a_rerun_edits_the_days_issue(self):
        found = mock.Mock(status_code=200, json=lambda: [{"number": 5, "title": pr.TITLE.format(day="2026-12-21")}])
        found.raise_for_status = mock.Mock()
        with mock.patch("perf_report.gh_get", return_value=found), \
                mock.patch("perf_report.update_issue_body") as update, \
                mock.patch("perf_report.create_github_issue") as create:
            self.assertEqual(pr.publish_issue("t", "b/r", date(2026, 12, 21), "body"), 5)
        update.assert_called_once_with("t", "b/r", 5, "body")
        create.assert_not_called()

    def test_the_first_run_of_a_day_opens_one(self):
        none = mock.Mock(status_code=200, json=lambda: [{"number": 5, "title": pr.TITLE.format(day="2026-12-20")}])
        none.raise_for_status = mock.Mock()
        with mock.patch("perf_report.gh_get", return_value=none), \
                mock.patch("perf_report.create_github_issue", return_value={"number": 6}) as create:
            self.assertEqual(pr.publish_issue("t", "b/r", date(2026, 12, 21), "body"), 6)
        self.assertEqual(create.call_args.kwargs["labels"], [pr.LABEL])
        self.assertEqual(create.call_args.args[1], "[InferenceX Daily Report] MI355X vs B200/B300 - 2026-12-21")

    def test_an_image_written_by_an_earlier_try_is_done(self):
        st = pr.GitHubReportStore("t", "b/r")
        exists = mock.Mock(status_code=422, ok=False)
        exists.raise_for_status = mock.Mock(side_effect=requests.HTTPError("422"))
        with mock.patch("perf_report.requests.put", return_value=exists) as put, \
                mock.patch.object(st, "has", return_value=True):
            st.put_bytes("images/x.png", b"png", "m")
        self.assertEqual(put.call_count, 1)
        self.assertEqual(st.url("images/x.png"), "https://raw.githubusercontent.com/b/r/perf-report/images/x.png")

    def test_an_image_write_is_sent_again_after_a_server_error_or_no_answer(self):
        st = pr.GitHubReportStore("t", "b/r")
        bad, ok = mock.Mock(status_code=502, ok=False), mock.Mock(status_code=201, ok=True)
        with mock.patch("perf_report.requests.put", side_effect=[bad, requests.ConnectionError("reset"), ok]) as put, \
                mock.patch.object(st, "has", return_value=False), mock.patch("perf_report.time.sleep"):
            st.put_bytes("images/x.png", b"png", "m")
        self.assertEqual(put.call_count, 3)
        # A conflict (the branch moved meanwhile) is sent again too.
        conflict = mock.Mock(status_code=409, ok=False)
        with mock.patch("perf_report.requests.put", side_effect=[conflict, ok]) as put, \
                mock.patch.object(st, "has", return_value=False), mock.patch("perf_report.time.sleep"):
            st.put_bytes("images/x.png", b"png", "m")
        self.assertEqual(put.call_count, 2)
        # A refusal that sending again will not change is raised at once.
        denied = mock.Mock(status_code=403, ok=False, raise_for_status=mock.Mock(side_effect=requests.HTTPError("403")))
        with mock.patch("perf_report.requests.put", return_value=denied) as put, mock.patch("perf_report.time.sleep"):
            with self.assertRaises(requests.HTTPError):
                st.put_bytes("images/x.png", b"png", "m")
        self.assertEqual(put.call_count, 1)

    def test_has_is_false_without_the_file_or_the_branch_and_retried(self):
        st = pr.GitHubReportStore("t", "b/r")
        with mock.patch("perf_report.gh_get", return_value=mock.Mock(status_code=404)) as get:
            self.assertFalse(st.has("images/x.png"))
        self.assertEqual(get.call_args.kwargs["params"], {"ref": "perf-report"})
        with mock.patch("perf_report.gh_get", return_value=mock.Mock(status_code=200)):
            self.assertTrue(st.has("images/x.png"))
        denied = mock.Mock(status_code=403, raise_for_status=mock.Mock(side_effect=requests.HTTPError("403")))
        with mock.patch("perf_report.gh_get", return_value=denied), self.assertRaises(requests.HTTPError):
            st.has("images/x.png")

    def test_the_days_issue_is_found_past_the_first_page(self):
        issues = [{"number": n, "title": pr.TITLE.format(day=(date(2027, 3, 1) - pr.timedelta(days=n)).isoformat()),
                   "created_at": (date(2027, 3, 1) - pr.timedelta(days=n)).isoformat() + "T15:30:00Z"}
                  for n in range(150) if n != 30]  # no issue 30 days back

        def page(url, headers, params):
            i = (params["page"] - 1) * params["per_page"]
            resp = mock.Mock(status_code=200, raise_for_status=mock.Mock())
            resp.json.return_value = issues[i:i + params["per_page"]]
            return resp
        with mock.patch("perf_report.gh_get", side_effect=page) as get:
            self.assertEqual(pr.find_report_issue("t", "b/r", date(2027, 3, 1) - pr.timedelta(days=120)), 120)
            self.assertEqual(get.call_count, 2)
            # A day without an issue: the pages stop at the first issue opened before it.
            get.reset_mock()
            self.assertIsNone(pr.find_report_issue("t", "b/r", date(2027, 3, 1) - pr.timedelta(days=30)))
            self.assertEqual(get.call_count, 1)

    def test_the_branch_starts_with_its_own_readme(self):
        st = pr.GitHubReportStore("t", "b/r")
        posted = []

        def post(url, json=None, **kw):
            posted.append((url, json))
            return mock.Mock(status_code=201, json=lambda: {"sha": "s"}, raise_for_status=mock.Mock())
        with mock.patch("ledger.gh_get", return_value=mock.Mock(status_code=404)), \
                mock.patch("ledger.requests.post", side_effect=post):
            st.ensure_branch(readme=pr.BRANCH_README)
        self.assertEqual(posted[0][1]["tree"][0]["content"], pr.BRANCH_README)
        self.assertEqual(posted[1][1]["message"], "perf-report: start")
        self.assertEqual(posted[2][1]["ref"], "refs/heads/perf-report")


if __name__ == "__main__":
    unittest.main()
