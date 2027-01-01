import json
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import perf_compare as pc  # noqa: E402
import perf_report as pr  # noqa: E402

REAL_COMPARE_SHOTS = pr.take_compare_shots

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
    "hardware": [{"key": "mi355x", "label": "MI355X", "vendor": "AMD"}, {"key": "mi300x", "label": "MI300X", "vendor": "AMD"},
                 {"key": "b200", "label": "B200", "vendor": "NVIDIA"}, {"key": "b300", "label": "B300", "vendor": "NVIDIA"},
                 {"key": "x1", "label": "X1 @octocat", "vendor": "Acme"}],
    "frameworks": [{"key": "sglang", "label": "SGLang"}, {"key": "vllm", "label": "vLLM"}],
    "scenarios": [{"key": "agentic-traces", "label": "Agentic"}, {"key": "8k/1k", "label": "8K / 1K"}],
}
LABELS = pr.labels_of(OPTIONS)


def fake_compare_shots(page, plans):
    """``take_compare_shots()`` without a browser; the page it would open is there."""
    assert Path(page).is_file(), page
    return {plan["path"]: {"png": b"PNG" + plan["path"].encode()} for plan in plans}


def setUpModule():
    """No test opens a browser for the comparison's charts."""
    patch = mock.patch("perf_report.take_compare_shots", side_effect=fake_compare_shots)
    patch.start()
    unittest.addModuleCleanup(patch.stop)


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

    def __init__(self, rows, as_of=None, fail=(), odd=(), news=()):
        self.rows, self.as_of, self.fail, self.odd, self.calls = rows, as_of or {}, set(fail), set(odd), []
        self.news = news

    def __call__(self, path, params=None):
        self.calls.append((path, params))
        if path == "views/options":
            return OPTIONS
        if path == "news":
            if self.news is None:
                raise pr.InferenceXError("down")
            return {"entries": list(self.news)}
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
        result = {"compare_errors": {}, "compare_tried": 0,
                  **(result or {"body": "report\n", "issue": None, "errors": {}, "charts": 1, "tried": 0})}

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
        # Neither InferenceX's charts nor the comparison's hide that all of the other failed.
        self.assertEqual(self.main([], {**failed, "compare_tried": 3})[0], 1)
        self.assertEqual(self.main([], {**some, "compare_errors": {"compare/a.png": "x"}, "compare_tried": 1})[0], 1)
        self.assertEqual(self.main([], {**some, "compare_errors": {"compare/a.png": "x"}, "compare_tried": 2})[0], 0)

    def test_local_and_dry_run_do_not_go_together(self):
        with self.assertRaises(SystemExit):
            self.main(["--local", "d", "--dry-run"])

    def test_a_past_day_is_read_as_of_it_and_a_future_one_refused(self):
        rc, run, _ = self.main(["--dry-run", "--date", "2026-12-15"])
        self.assertEqual((rc, run.call_args.args[1], run.call_args.kwargs["as_of"]), (0, date(2026, 12, 15), True))
        rc, run, _ = self.main(["--date", "2026-12-22"])
        self.assertEqual(rc, 1)
        run.assert_not_called()
        for bad in ("2026-13-01", "yesterday", "2026-12-21; rm"):
            rc, run, _ = self.main(["--dry-run", "--date", bad])
            self.assertEqual(rc, 1, bad)
            run.assert_not_called()

    def test_the_scheduled_run_after_midnight_reads_inferencex_now(self):
        # The day job picked the day before 00:00 UTC; the run gets there after: it is still live.
        rc, run, _ = self.main(["--dry-run", "--date", "2026-12-20", "--live"])
        self.assertEqual((rc, run.call_args.kwargs["as_of"]), (0, False))
        rc, run, _ = self.main(["--dry-run", "--date", "2026-12-21", "--live"])
        self.assertFalse(run.call_args.kwargs["as_of"])
        # A day earlier than that is a re-run of an old day whatever it says: as of the day.
        rc, run, _ = self.main(["--dry-run", "--date", "2026-12-19", "--live"])
        self.assertTrue(run.call_args.kwargs["as_of"])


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
                mock.patch("perf_report.update_issue_body") as update, \
                mock.patch("perf_report.create_github_issue", return_value={"number": 6}) as create:
            self.assertEqual(pr.publish_issue("t", "b/r", date(2026, 12, 21), "body"), 6)
        self.assertEqual(create.call_args.kwargs["labels"], [pr.LABEL])
        self.assertEqual(create.call_args.args[1], "[InferenceX Daily Report] MI355X vs B200/B300 - 2026-12-21")
        # GitHub refuses a new issue's long body: it opens short, and the report goes in by an edit.
        self.assertEqual(create.call_args.args[2], "The report follows.")
        update.assert_called_once_with("t", "b/r", 6, "body")

    def test_an_oversized_body_loses_the_every_curve_table_not_more(self):
        table = "<details><summary>Every tracked curve</summary>\n\n" + "| x |\n" * 70_000 + "\n</details>\n"
        body = ("## Perf impact\n<details><summary><b>Low priority (1)</b></summary>\n\n- a\n\n</details>\n"
                "## Changes since\n" + table + "<sub>end</sub>\n")
        fitted = pr._fit(body)
        self.assertLess(len(fitted), len(body))
        self.assertEqual(fitted.count("## Changes since"), 1)
        self.assertNotIn("| x |", fitted)
        self.assertIn("Low priority (1)", fitted)
        self.assertTrue(fitted.endswith("(The table of every curve did not fit.)\n\n<sub>end</sub>\n"))
        self.assertEqual(pr._fit("x" * 300_000), "x" * 300_000)  # no table to cut
        # Agent text that names the table, above code's own, cuts nothing of the notes.
        noted = body.replace("- a\n", "- a `<details><summary>Every tracked curve` b\n")
        fitted = pr._fit(noted)
        self.assertIn("- a `<details><summary>Every tracked curve` b", fitted)
        self.assertIn("## Changes since", fitted)
        self.assertNotIn("| x |", fitted)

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



class TestChangelogEntries(unittest.TestCase):
    def test_a_runs_inferencex_pr_is_kept_once_with_its_refs(self):
        entry = {"workflow_run_id": 7, "pr_link": "https://github.com/SemiAnalysisAI/InferenceX/pull/5860",
                 "description": "Update  SGLang\nto 2e64d25d", "config_keys": ["glm5-fp4-b200"],
                 "base_ref": "125c038b", "head_ref": "5121114a"}
        data = {"dates": [{"runs": [{"github_run_id": 7, "name": "Run Sweep - GLM", "html_url": "u"}],
                           "changelogs": [entry]},
                          {"runs": [], "changelogs": [entry, {**entry, "workflow_run_id": 8, "base_ref": "origin/main"}]}]}
        with mock.patch("perf_report.infx_get", return_value=data):
            runs = pr.read_changelog("2026-12-20", "2026-12-21")
        self.assertEqual(runs["7"]["name"], "GLM")
        self.assertEqual(runs["7"]["changes"], [{"pr": entry["pr_link"], "description": "Update SGLang to 2e64d25d",
                                                 "keys": ["glm5-fp4-b200"], "base": "125c038b", "head": "5121114a"}])
        self.assertEqual(runs["8"]["changes"][0]["base"], "origin/main")  # an entry with no run row is kept too


class TestImageSource(unittest.TestCase):
    def test_what_a_tag_says_of_the_code(self):
        sha40 = "124544149d" + "0" * 30
        self.assertEqual(pr.image_source("sglang:nightly-dev-cu13-20261215-2e64d25d"),
                         {"repo": "sgl-project/sglang", "kind": "commit", "ref": "2e64d25d"})
        self.assertEqual(pr.image_source("sglang:nightly-dev-20261215-2e64d25d")["ref"], "2e64d25d")
        self.assertEqual(pr.image_source("sglang-rocm:v0.5.23-rocm10-mi35x-20261209"),
                         {"repo": "sgl-project/sglang", "kind": "rocm-nightly", "rocm": "rocm10", "ref": "20261209",
                          "workflow": "release-docker-amd-rocm10.yml", "exact": True})
        # ROCm 7.2.0 and 7.2.4 nightlies come from one workflow, not from release-docker-amd-<rocm>.yml.
        for rocm in ("rocm720", "rocm724"):
            self.assertEqual(pr.image_source(f"sglang-rocm:v0.5.23-{rocm}-mi35x-20261105")["workflow"],
                             "release-docker-amd-rocm720-nightly.yml")
        self.assertIsNone(pr.image_source("sglang-rocm:v0.5.23-rocm999-mi35x-20261105")["workflow"])
        self.assertEqual(pr.image_source("sglang:v1.0.1-cu130"), {"repo": "sgl-project/sglang", "kind": "tag", "ref": "v1.0.1"})
        self.assertEqual(pr.image_source("sglang:v0.5.22-rocm720-mi35x")["ref"], "v0.5.22")
        self.assertEqual(pr.image_source(f"vllm-openai:cu134-nightly-{sha40}"),
                         {"repo": "vllm-project/vllm", "kind": "commit", "ref": sha40})
        self.assertEqual(pr.image_source(f"vllm-openai-rocm:nightly-{sha40}")["repo"], "vllm-project/vllm")
        self.assertEqual(pr.image_source(f"vllm-openai-rocm:nightly-rocm101-{sha40}")["ref"], sha40)
        for tag in ("vllm-openai-rocm:v0.33.0", "vllm-openai:v0.35.0"):
            self.assertEqual(pr.image_source(tag), {"repo": "vllm-project/vllm", "kind": "tag", "ref": tag.split(":")[1]})
        for custom in ("sglang:dev-minimax-m31-flash", "vllm-openai:kimi-k31-mc", "vllm-openai-rocm:amazon-fmr-ergo-92248b2d",
                       "sglang-staging:k31-agentx-rocm10-mi35x-4e37a95", ""):
            self.assertIsNone(pr.image_source(custom), custom)

    def test_a_range_only_between_commits_or_tags_of_one_repo(self):
        self.assertEqual(pr.compare_url("sglang:nightly-dev-cu13-20261128-96367507", "sglang:nightly-dev-cu13-20261215-2e64d25d"),
                         "https://github.com/sgl-project/sglang/compare/96367507...2e64d25d")
        self.assertEqual(pr.compare_url("sglang:v1.0.0-cu130", "sglang:v1.0.1-cu130"),
                         "https://github.com/sgl-project/sglang/compare/v1.0.0...v1.0.1")
        self.assertIsNone(pr.compare_url("sglang:v1.0.0-cu130", "sglang:v1.0.0-cu130"))
        self.assertIsNone(pr.compare_url("sglang-rocm:v0.5.23-rocm10-mi35x-20261205", "sglang-rocm:v0.5.23-rocm10-mi35x-20261209"))
        self.assertIsNone(pr.compare_url("sglang:dev-minimax-m31-flash", "sglang:nightly-dev-cu13-20261215-2e64d25d"))
        self.assertIsNone(pr.compare_url("sglang:nightly-dev-cu13-20261215-2e64d25d", "vllm-openai:nightly-" + "a" * 40))
        self.assertEqual(pr.compare_url("vllm-openai-rocm:v0.32.0", "vllm-openai-rocm:v0.33.0"),
                         "https://github.com/vllm-project/vllm/compare/v0.32.0...v0.33.0")

    def test_what_the_agent_is_told_of_an_image_is_data(self):
        self.assertEqual(pr._source_text("sglang-rocm:v0.5.23-rocm10-mi35x-20261105"),
                         "sgl-project/sglang's rocm10 ROCm nightly of 2026-11-05: main at the `head_sha` of that "
                         "day's scheduled `release-docker-amd-rocm10.yml` run")
        # ROCm 7.2's build clones main when it gets there: the image can be newer than head_sha.
        self.assertEqual(pr._source_text("sglang-rocm:v0.5.23-rocm720-mi35x-20261105"),
                         "sgl-project/sglang's rocm720 ROCm nightly of 2026-11-05: main as that day's scheduled "
                         "`release-docker-amd-rocm720-nightly.yml` run cloned it in its build job, at or after the "
                         "run's `head_sha` (the job's log has when)")
        self.assertEqual(pr._source_text("sglang:dev-x"), "a custom tag: its digest is its only identity")


def change(gpu, old_y, new_y, kind="updated", untracked=False, fw="sglang", spec="draft_model"):
    """A change of one curve whose throughput goes from old_y to new_y at every point."""
    old = curve(gpu, [(10, old_y), (20, old_y / 2)], fw=fw, spec=spec) if old_y else None
    new = curve(gpu, [(10, new_y), (20, new_y / 2)], fw=fw, spec=spec) if new_y else None
    if new:
        new["points"] = [[*p[:3], p[3] + "n", p[4]] for p in new["points"]]
    key = pr.curve_key("Muse-Spark-Open", {"scenario": "agentic-traces", "precision": "fp4", "framework": fw,
                                            "spec_method": spec, "hardware": gpu})
    if kind == "gone":
        return {"kind": "gone", "key": key, "curve": old, "untracked": untracked}
    if kind == "new":
        return {"kind": "new", "key": key, "curve": new}
    return {"kind": "updated", "key": key, "curve": new, "old": old, "delta": pr.ratio(new["points"], old["points"])}


G = ("Muse-Spark-Open", "agentic-traces", "fp4", "sglang", "draft_model")


def vs(**ratios):
    return {G: {gpu: ({"ratio": r, "lo": 10, "hi": 20} if r is not None else None) for gpu, r in ratios.items()}}


class TestPriority(unittest.TestCase):
    def rank(self, ch, now=None, was=None):
        return pr.event_priority(ch, pr._gaps(ch, now or {}, was or {}))

    def test_a_change_counts_as_the_report_shows_it(self):
        ch = change("mi355x", 100, 90.04)  # -9.96%, shown as -10.0%
        self.assertEqual(pr._pct(ch["delta"]["ratio"]), "**▼ -10.0%**")
        # The mark goes by the number shown: -2.96% shows as -3.0%, which is significant.
        self.assertEqual((pr._pct(0.9704), pr._pct(0.9706), pr._pct(1.0296)), ("**▼ -3.0%**", "≈ -2.9%", "**▲ +3.0%**"))
        self.assertEqual(self.rank(ch), ("high", ["MI355X throughput -10.0%"]))

    def test_a_curve_of_a_deprecated_workload_is_not_a_lost_curve(self):
        gone = change("mi355x", 100, None, kind="gone")
        self.assertEqual(self.rank(gone)[0], "high")
        self.assertEqual(self.rank({**gone, "deprecated": True}), ("low", []))

    def test_mi355x_losses_rank_by_size(self):
        self.assertEqual(self.rank(change("mi355x", 100, 88)), ("high", ["MI355X throughput -12.0%"]))
        self.assertEqual(self.rank(change("mi355x", 100, 95))[0], "medium")
        self.assertEqual(self.rank(change("mi355x", 100, 98)), ("low", []))
        self.assertEqual(self.rank(change("mi355x", 100, 130)), ("low", []))  # a gain needs no attention

    def test_mi355x_falling_behind_is_high_whatever_its_own_change(self):
        level, why = self.rank(change("b200", 100, 108), vs(b200=0.95), vs(b200=1.04))
        self.assertEqual((level, why), ("high", ["MI355X fell behind B200: 1.04× → 0.95×"]))
        # As the report shows the ratios: 1.004 and 0.996 are both 1.00×.
        self.assertEqual(self.rank(change("b200", 100, 101), vs(b200=0.996), vs(b200=1.004))[0], "low")

    def test_lost_ground_and_nvidia_gains_are_medium(self):
        self.assertEqual(self.rank(change("b300", 100, 101), vs(b300=1.5), vs(b300=1.8)),
                         ("medium", ["MI355X vs B300 1.80× → 1.50×"]))
        self.assertEqual(self.rank(change("b200", None, 100, kind="new"), vs(b200=0.8), vs()),
                         ("medium", ["MI355X behind B200 on a new comparison: 0.80×"]))
        self.assertEqual(self.rank(change("b200", 100, 115), vs(b200=1.9), vs(b200=2.0))[0], "medium")
        # An NVIDIA curve MI355X is not compared with (no MI355X curve of its group) is low.
        self.assertEqual(self.rank(change("b200", 100, 115))[0], "low")

    def test_an_mi355x_curve_gone_is_high_unless_its_model_went(self):
        self.assertEqual(self.rank(change("mi355x", 100, None, kind="gone"))[0], "high")
        self.assertEqual(self.rank(change("mi355x", 100, None, kind="gone", untracked=True))[0], "low")

    def test_events_highest_priority_first_numbered_with_a_key_and_fingerprint(self):
        found = [change("b200", 100, 101), change("mi355x", 100, 85), change("b300", 100, 101, fw="vllm")]
        evs = pr.events(found, {}, {}, pr._order([MUSE]))
        self.assertEqual([(e["id"], e["priority"], e["curve"]["gpu"]) for e in evs],
                         [("E1", "high", "mi355x"), ("E2", "low", "b200"), ("E3", "low", "b300")])
        self.assertEqual(evs[0]["event"], "updated|" + found[1]["key"])
        again = pr.events([change("mi355x", 100, 85)], {}, {}, pr._order([MUSE]))
        self.assertEqual(again[0]["fp"], evs[0]["fp"])
        self.assertNotEqual(pr.events([change("mi355x", 100, 84)], {}, {}, pr._order([MUSE]))[0]["fp"], evs[0]["fp"])


def raw_notes(**extra):
    note = {"why": {"confidence": "HIGH", "text": "[#1](https://github.com/sgl-project/sglang/pull/1) did it",
                    "disconfirming": ""},
            "prs": [{"repo": "sgl-project/sglang", "pr": 1, "role": "cause", "confidence": "FACT", "note": "n @x"},
                    {"repo": "SemiAnalysisAI/InferenceX", "pr": "#5860", "role": "recipe", "confidence": "LOW"}],
            "todo": "Ask @someone to rerun", "evidence": ["https://github.com/sgl-project/sglang/pull/1",
                                                         "https://example.com/x", "https://github.com/a/b/pull/1)@x"]}
    return {"summary": "the day", "events": {"E1": {**note, **extra}, "E7": {"todo": "x"}}}


class TestValidateAnalysis(unittest.TestCase):
    def test_every_field_is_checked(self):
        notes, dropped = pr.validate_analysis(raw_notes(), {"E1"})
        n = notes["events"]["E1"]
        self.assertEqual(list(notes["events"]), ["E1"])
        self.assertIn("E7: not a change the agent was asked about", dropped)
        self.assertEqual(n["evidence"], ["https://github.com/sgl-project/sglang/pull/1"])
        self.assertEqual(n["why"]["confidence"], "HIGH")
        self.assertEqual(n["why"]["disconfirming"], "none found")
        self.assertEqual([(p["repo"], p["number"], p["role"], p["confidence"]) for p in n["prs"]],
                         [("sgl-project/sglang", 1, "cause", "HIGH"), ("SemiAnalysisAI/InferenceX", 5860, "recipe", "LOW")])
        self.assertNotIn("@x", n["prs"][0]["note"])
        self.assertNotIn("@someone", n["todo"])

    def test_a_certain_cause_needs_a_link_and_a_cause_pr_needs_a_cause(self):
        notes, dropped = pr.validate_analysis(raw_notes(evidence=[]), {"E1"})
        self.assertEqual(notes["events"]["E1"]["why"]["confidence"], "MEDIUM")
        self.assertEqual(notes["events"]["E1"]["prs"][0]["confidence"], "MEDIUM")
        notes, dropped = pr.validate_analysis(raw_notes(why={"confidence": "sure"}), {"E1"})
        self.assertEqual([p["role"] for p in notes["events"]["E1"]["prs"]], ["recipe"])
        self.assertIn("E1: sgl-project/sglang#1 as the cause, with no cause given", dropped)
        notes, _ = pr.validate_analysis(raw_notes(why={"confidence": "sure", "text": "t"}), {"E1"})
        self.assertEqual(notes["events"]["E1"]["why"]["confidence"], "SPECULATION")

    def test_prs_are_capped_and_named_once(self):
        prs = [{"repo": "vllm-project/vllm", "pr": n, "role": "odd"} for n in (1, 1, 2, 3, 4, 5, 6)]
        notes, dropped = pr.validate_analysis(raw_notes(prs=prs + ["no pr"]), {"E1"})
        got = notes["events"]["E1"]["prs"]
        self.assertEqual([p["number"] for p in got], [1, 2, 3, 4, 5])
        self.assertEqual({p["role"] for p in got}, {"related"})
        self.assertIn("E1: 1 PRs over 5", dropped)

    def test_an_evidence_link_has_a_length_limit(self):
        long = "https://github.com/a/b/blob/" + "x" * 300
        notes, _ = pr.validate_analysis(raw_notes(evidence=[long, "https://github.com/a/b/pull/2"]), {"E1"})
        self.assertEqual(notes["events"]["E1"]["evidence"], ["https://github.com/a/b/pull/2"])

    def test_not_notes_are_no_notes(self):
        self.assertEqual(pr.validate_analysis({"summary": "x"}, {"E1"}), (None, ["the analysis has no events object"]))
        self.assertIsNone(pr.validate_analysis([], {"E1"})[0])

    def test_the_last_block_counts(self):
        text = ("draft\n```json inferencex-analysis\n{\"events\": {}}\n```\nfinal\n"
                "```json inferencex-analysis\n{\"summary\": \"b\", \"events\": {}}\n```\n")
        self.assertEqual(pr.parse_analysis(text), {"summary": "b", "events": {}})
        self.assertIsNone(pr.parse_analysis("```json inferencex-analysis\n{broken\n```\n"))
        self.assertIsNone(pr.parse_analysis("no block"))


def pull(status=200, **body):
    return mock.Mock(status_code=status, ok=status < 400, json=lambda: body)


class TestCheckPrs(unittest.TestCase):
    NOTES = {"k": {"why": {"confidence": "LOW"}, "prs": [
        {"repo": "sgl-project/sglang", "number": 1, "role": "cause", "confidence": "LOW", "note": ""},
        {"repo": "vllm-project/vllm", "number": 2, "role": "related", "confidence": "LOW", "note": ""},
        {"repo": "SemiAnalysisAI/InferenceX", "number": 3, "role": "recipe", "confidence": "LOW", "note": ""}]}}

    def test_only_prs_github_has_are_shown_with_their_title_and_state(self):
        answers = {"sgl-project/sglang/pulls/1": pull(title="[Perf] x @y", merged_at="2026-12-01", state="closed"),
                   "vllm-project/vllm/pulls/2": pull(404),
                   "SemiAnalysisAI/InferenceX/pulls/3": pull(title="t", state="open", draft=True)}
        with mock.patch("perf_report.gh_get", side_effect=lambda url, **_: answers[url.split("/repos/")[1]]):
            notes, dropped = pr.check_prs(self.NOTES, "t")
        self.assertEqual([(p["number"], p["state"]) for p in notes["k"]["prs"]], [(1, "merged"), (3, "draft")])
        self.assertNotIn("@y", notes["k"]["prs"][0]["title"])
        self.assertEqual(dropped, ["vllm-project/vllm#2: no such PR"])

    def test_a_pr_code_could_not_read_is_left_out(self):
        notes, dropped = pr.check_prs(self.NOTES, "")
        self.assertNotIn("prs", notes["k"])
        self.assertEqual(len(dropped), 3)
        with mock.patch("perf_report.gh_get", return_value=pull(500)), mock.patch.object(pr, "ANALYSIS_PRS_MAX", 2):
            notes, dropped = pr.check_prs(self.NOTES, "t")
        self.assertEqual(dropped, ["sgl-project/sglang#1: could not be read (HTTP 500)",
                                   "vllm-project/vllm#2: could not be read (HTTP 500)",
                                   "SemiAnalysisAI/InferenceX#3: not checked: more than 2 PRs"])


    def test_a_link_to_a_pr_github_does_not_have_is_words_everywhere(self):
        real, fake = "https://github.com/sgl-project/sglang/pull/1", "https://github.com/sgl-project/sglang/pull/99999"
        notes = {"k": {"why": {"confidence": "LOW", "text": f"[#99999]({fake}) ([`abc`](https://github.com/x/y/commit/abc)) "
                                                           f"did it, not [#1]({real})", "disconfirming": f"see {fake}/files"},
                       "todo": f"Revert sgl-project/sglang#99999 ({fake})",
                       "prs": [{"repo": "sgl-project/sglang", "number": 1, "role": "related", "confidence": "LOW",
                                "note": f"after [the bad one]({fake})"}],
                       "evidence": [fake, real]}}
        answers = {"1": pull(title="ok", state="open"), "99999": pull(404)}
        with mock.patch("perf_report.gh_get", side_effect=lambda url, **_: answers[url.rsplit("/", 1)[1]]) as get:
            out, dropped = pr.check_prs(notes, "t")
        n = out["k"]
        self.assertEqual(n["why"]["text"], "sgl-project/sglang\\#\u200b99999 (no such PR) ([`abc`](https://github.com/x/y/commit/abc)) "
                                           f"did it, not [sgl-project/sglang\\#\u200b1]({real})")
        self.assertEqual(n["why"]["disconfirming"], "see sgl-project/sglang\\#\u200b99999 (no such PR)")
        self.assertNotIn(fake, json.dumps(out))
        self.assertEqual(n["prs"][0]["note"], "after the bad one (sgl-project/sglang\\#\u200b99999: no such PR)")
        self.assertEqual(n["todo"], "Revert sgl-project/sglang\\#\u200b99999 (no such PR) (sgl-project/sglang\\#\u200b99999 (no such PR))")
        self.assertEqual(n["evidence"], [real])
        self.assertEqual(get.call_count, 2)  # each PR read once
        self.assertIn("the evidence link to sgl-project/sglang#99999: no such PR", dropped)

    def test_what_github_would_link_or_notify_is_words(self):
        reader = mock.Mock(side_effect=lambda repo, n: {"title": "t", "state": "open"} if n == 1 else "no such PR")
        for text, want in (
                ("#79 and (#5897) moved it, issue#4, 修复#13", "\\#ZW79 and (\\#ZW5897) moved it, issue\\#ZW4, 修复\\#ZW13"),
                ("GH-12, gh-3 and a/b@abc1234", "GH-ZW12, gh-ZW3 and a/b@ZWabc1234"),
                # an entity is its characters: none decodes to #, @ or /
                ("&#35;12 &#x23;12 &num;13 &commat;x a&sol;b&#x23;1", "&amp;\\#ZW35;12 &amp;\\#x23;12 &amp;num;13 &amp;commat;x "
                 "a&amp;sol;b&amp;\\#x23;1"),
                ("www.evil.com, HTTPS://evil.com/x, ftp://evil.com", "wwwZW.evil.com, HTTPS:ZW//evil.com/x, ftp:ZW//evil.com"),
                ("mail a@b.com", "mail a@ZWb.com")):
            dropped = []
            self.assertEqual(pr._safe_text(text, reader, dropped), want.replace("ZW", "\u200b"), text)
        # A PR's title is whoever opened it's: words.
        self.assertEqual(pr._pr_text({"repo": "a/b", "number": 1, "title": "Revert `#12` (fix GH-3) www.x.io https://x.io",
                                      "role": "fix", "confidence": "LOW"}),
                         "[a/b#1](https://github.com/a/b/pull/1) *Revert \\`\\#\u200b12\\` (fix GH-\u200b3) "
                         "www\u200b.x.io https:\u200b//x.io* (fix, LOW)")

    def test_only_code_makes_links_and_only_to_pages_it_checked(self):
        reader = mock.Mock(side_effect=lambda repo, n: "no such PR" if n in (2, 54560) else {"title": "t", "state": "open"})
        bad = "https://github.com/sgl-project/sglang/pull/54560"
        for text, want in (
                # kept: GitHub and InferenceX pages, PRs read first; owner/repo#N linked by code
                ("[SemiAnalysisAI/InferenceX#5897](https://github.com/SemiAnalysisAI/InferenceX/pull/5897) "
                 "([`2e25e893`](https://github.com/x/y/commit/2e25e893)) and a/b#3, not a/b#2",
                 "[SemiAnalysisAI/InferenceX\\#ZW5897](https://github.com/SemiAnalysisAI/InferenceX/pull/5897) "
                 "([`2e25e893`](https://github.com/x/y/commit/2e25e893)) and [a/b\\#ZW3](https://github.com/a/b/pull/3), "
                 "not a/b\\#ZW2 (no such PR)"),
                ("see https://github.com/x/y/blob/s/f.py#L10-L20.", "see [`github.com/x/y/blob/s/f.py#L10-L20`]"
                 "(https://github.com/x/y/blob/s/f.py#L10-L20)."),
                ("[InferenceX](https://inferencex.semianalysis.com?model=x&gpu=y) and https://inferencex.semianalysis.com",
                 "[InferenceX](https://inferencex.semianalysis.com?model=x&amp;gpu=y) and "
                 "[`inferencex.semianalysis.com`](https://inferencex.semianalysis.com)"),
                ("an issue URL is read as a PR: https://github.com/a/b/issues/2", "an issue URL is read as a PR: a/b\\#ZW2 (no such PR)"),
                # a PR that is not there: words, whatever the label or destination looks like
                (f"[[AMD] Bump aiter (#54560)]({bad}) moved it",
                 "\\[AMD\\] Bump aiter (\\#ZW54560) (sgl-project/sglang\\#ZW54560: no such PR) moved it"),
                # a PR's link says code's own reference; the agent's words go beside it
                ("[[AMD] Fix (#1)](https://github.com/a/b/pull/1)",
                 "\\[AMD\\] Fix (\\#ZW1) ([a/b\\#ZW1](https://github.com/a/b/pull/1))"),
                (f"[x](<{bad}>) moved it", "x (sgl-project/sglang\\#ZW54560: no such PR) moved it"),
                # anywhere else: words
                ("[Fix it here](https://evil.example/x) and https://evil.example/y", "Fix it here and https:ZW//evil.example/y"),
                ('[x](//evil.com "t"), [y]( //evil.com ), [z](https:\\/\\/evil.com)', "x, y, z"),
                ("[x](//evil.com/a(b)) [[[a]]](//evil.com)", "\\[x\\](//evil.com/a(b)) \\[\\[\\[a\\]\\]\\](//evil.com)"),
                ("https://github.com/a/b/pull/1/../../../../evil/repo/pull/9", "https:ZW//github.com/a/b/pull/1/../../../../evil/repo/pull/9"),
                ("https://github.com/a/b/blob/%2e%2e/x https://github.com.evil.io/a https://u@github.com/a",
                 "https:ZW//github.com/a/b/blob/%2e%2e/x https:ZW//github.com.evil.io/a https:ZW//u@ZWgithub.com/a"),
                # no link or image inside a kept link's label
                ("[x [a](https://evil.com)](https://github.com/y)", "[x \\[a\\](https:ZW//evil.com)](https://github.com/y)"),
                ("[![i](https://evil.com/p.png)](https://github.com/y)", "[\\!\\[i\\](https:ZW//evil.com/p.png)](https://github.com/y)"),
                # no HTML, escaped or not
                ("All fine. <details><summary>Every tracked curve \\<img src=//e.io/p.png>",
                 "All fine. &lt;details&gt;&lt;summary&gt;Every tracked curve \\\\&lt;img src=//e.io/p.png&gt;"),
                # code spans are code, in a fence of code's own; an unclosed one is words
                ("`<b>` ``a`b`` x \\`[a](https://evil.com)` y `open", "`<b>` ``a`b`` x \\\\`[a](https://evil.com)` y \\`open"),
                ("x `[a](https://evil.com)`` y", "x \\`a\\`\\` y"),
                # no emphasis, math, table cell or list
                ("- 3*4_5 ~x~ $5 | a", "- 3\\*4\\_5 \\~x\\~ \\$5 \\| a")):
            dropped = []
            got = pr._safe_text(text, reader, dropped)
            self.assertEqual(got, want.replace("ZW", "\u200b"), text)
            self.assertNotIn(f"]({bad}", got)
            if "`" not in text:  # (in a code span, which links nothing, the want above says it all)
                self.assertNotRegex(got, r"(?<!\\)\]\((?!https://(github\.com|inferencex\.semianalysis\.com)[/?)])")
        dropped = []
        pr._safe_text("[a](https://evil.example/x) https://github.com/a/./b", reader, dropped)
        self.assertEqual(dropped, ["a link to https://evil.example/x: not GitHub or InferenceX",
                                   "a link to https://github.com/a/./b: not a plain path"])

    def test_what_pieces_make_together_is_escaped_together(self):
        """A dropped link leaves its label as words next to other words or code: what they make
        side by side (a code fence, #N, an autolink) is escaped as one text."""
        reader = mock.Mock(side_effect=lambda repo, n: "no such PR" if n == 2 else {"title": "t", "state": "open"})
        for text, want in (
                # two code spans side by side stay two (`a``b` would be one span)
                ("`a`[`b`](https://evil.com)", "`a`ZW`b`"),
                ("[`a`](https://evil.com)[`b`](https://evil.io)", "`a`ZW`b`"),
                ("#[12](https://evil.com), @[x](https://evil.com), www[.](https://evil.com)evil.io, "
                 "https[:](https://e.com)//evil.io", "\\#ZW12, @ZWx, wwwZW.evil.io, https:ZW//evil.io"),
                ("a/b[#](https://evil.com)3 and gh[-](https://evil.com)7", "a/b\\#ZW3 and gh-ZW7"),
                # a PR's .diff or .patch is the PR, read like it; any other suffix, or an encoded path, is words
                ("https://github.com/a/b/pull/2.diff https://github.com/a/b/pull/3.patch https://github.com/a/b/pull/3.txt",
                 "a/b\\#ZW2 (no such PR) [a/b\\#ZW3](https://github.com/a/b/pull/3.patch) "
                 "https:ZW//github.com/a/b/pull/3.txt"),
                ("https://github.com/a/b/blob/x%20y/f.py", "https:ZW//github.com/a/b/blob/x%20y/f.py"),
                # an HTML comment _text() already broke is escaped once, not twice
                ("a --> b <!-- c", "a --&gt; b &lt;\\!-- c")):
            self.assertEqual(pr._safe_text(pr._text(text, 900), reader, []), want.replace("ZW", "\u200b"), text)
        self.assertEqual(reader.call_count, 2)  # a/b#2 and a/b#3

    def test_a_link_says_what_it_opens(self):
        """Words that name a PR link to that PR, read; a list is a list; a PR's number is ASCII."""
        calls = []

        def reader(repo, n):
            calls.append((repo, n))
            return "no such PR" if n in (2, 99999) else {"title": "t", "state": "open"}
        for text, want, reads in (
                # /pulls/N is GitHub's list of PRs, as /pulls?q= and /issues?q= are: pages like any other
                ("https://github.com/a/b/pulls/7 and https://github.com/a/b/pulls?q=is%3Aopen+aiter",
                 "[`github.com/a/b/pulls/7`](https://github.com/a/b/pulls/7) and "
                 "[`github.com/a/b/pulls?q=is%3Aopen+aiter`](https://github.com/a/b/pulls?q=is%3Aopen+aiter)", []),
                # anything but a number after /pull/ is no PR; /Pull/3 is GitHub's /pull/3
                ("https://github.com/a/b/pull/abc and https://github.com/a/b/Pull/3/files",
                 "https:ZW//github.com/a/b/pull/abc and [a/b\\#ZW3](https://github.com/a/b/pull/3/files)", [("a/b", 3)]),
                # a number int() reads but GitHub does not: not read, not linked
                ("https://github.com/a/b/pull/\uff13 https://github.com/a/b/issues/\u0663",
                 "https:ZW//github.com/a/b/pull/\uff13 https:ZW//github.com/a/b/issues/\u0663", []),
                # words that name another PR than the link opens: those words (their PR read), then the link
                ("caused by [a/b#99999](https://github.com/a/b/pull/3)",
                 "caused by a/b\\#ZW99999 (no such PR) ([a/b\\#ZW3](https://github.com/a/b/pull/3))",
                 [("a/b", 3), ("a/b", 99999)]),
                ("[https://github.com/a/b/pull/2](https://github.com/a/b/pull/3)",
                 "a/b\\#ZW2 (no such PR) ([a/b\\#ZW3](https://github.com/a/b/pull/3))", [("a/b", 3), ("a/b", 2)]),
                ("[#\u200b5](https://github.com/a/b/pull/3)", "\\#ZW5 ([a/b\\#ZW3](https://github.com/a/b/pull/3))",
                 [("a/b", 3)]),
                ("[#99999](https://github.com/a/b)", "\\#ZW99999 ([`github.com/a/b`](https://github.com/a/b))", []),
                # a PR's link says code's own reference, with the agent's words beside it unless they say
                # only that, so the words never name a PR it does not open, however they write it
                (("[the fix (#3)](https://github.com/a/b/pull/3) [A/B#3](https://github.com/a/b/pull/3.diff) "
                  "[GH-3](https://github.com/a/b/issues/3) [https://github.com/a/b/pull/3/files](https://github.com/a/b/pull/3/files)"),
                 ("the fix (\\#ZW3) ([a/b\\#ZW3](https://github.com/a/b/pull/3)) [a/b\\#ZW3](https://github.com/a/b/pull/3.diff) "
                  "[a/b\\#ZW3](https://github.com/a/b/issues/3) [a/b\\#ZW3](https://github.com/a/b/pull/3/files)"), [("a/b", 3)] * 4),
                ("caused by [vllm#3](https://github.com/sgl-project/sglang/pull/3) and [#4](https://github.com/vllm-project/vllm/pull/4)",
                 ("caused by vllm\\#ZW3 ([sgl-project/sglang\\#ZW3](https://github.com/sgl-project/sglang/pull/3)) and "
                  "[vllm-project/vllm\\#ZW4](https://github.com/vllm-project/vllm/pull/4)"),
                 [("sgl-project/sglang", 3), ("vllm-project/vllm", 4)]),
                ("[http://github.com/a/b/pull/99999](https://github.com/a/b/pull/7) [PR 99999](https://github.com/a/b/pull/7)",
                 ("http:ZW//github.com/a/b/pull/99999 ([a/b\\#ZW7](https://github.com/a/b/pull/7)) "
                  "PR 99999 ([a/b\\#ZW7](https://github.com/a/b/pull/7))"), [("a/b", 7), ("a/b", 7)]),
                # a PR that is not there says why once
                ("[a/b#2](https://github.com/a/b/pull/2) and [the bad one](https://github.com/a/b/pull/2)",
                 "a/b\\#ZW2 (no such PR) and the bad one (a/b\\#ZW2: no such PR)", [("a/b", 2), ("a/b", 2)]),
                # a link that opens no PR keeps the agent's words, unless a reader would take them to name one
                (("[PR 99999](https://inferencex.semianalysis.com/) [Bump (#5)](https://github.com/a/b/commit/abc1234) "
                  "[`2e25e893`](https://github.com/a/b/commit/2e25e893)"),
                 ("PR 99999 ([`inferencex.semianalysis.com/`](https://inferencex.semianalysis.com/)) "
                  "Bump (\\#ZW5) ([`github.com/a/b/commit/abc1234`](https://github.com/a/b/commit/abc1234)) "
                  "[`2e25e893`](https://github.com/a/b/commit/2e25e893)"), []),
                # an owner or repo of . or ..: words, never read (github.com/../evil is another path)
                ("see ../evil#3 and a/..#4 and a/.#5", "see ../evil\\#ZW3 and a/..\\#ZW4 and a/.\\#ZW5", [])):
            calls.clear()
            self.assertEqual(pr._safe_text(pr._text(text, 900), reader, []), want.replace("ZW", "\u200b"), text)
            self.assertEqual(calls, reads, text)
        self.assertIsNone(pr._EVIDENCE_RE.match("https://github.com/a/b/actions/runs/\uff13"))

    def test_what_a_reader_takes_to_name_a_pr(self):
        for words in ("#3", "a/b#3", "vllm#3", "GH-3", "gh\u20103", "GH\u20133", "PR 3", "PR3", "pr-3", "pull request 3",
                      "\uff033", "\ufe5f3", "#\u00ad3", "#\u200e3", "#\u20633", "#\u034f3", "`#3`",  # lookalikes, invisibles
                      "github.com/a/b/pull/3", "www.github.com/a/b/pull/3", "a/b/pull/3", "pull/3", "https://github.com/a/b//pull/3",
                      "https://github.com:443/a/b/issues/3", "https://e.example/https://github.com/a/b/pull/3"):
            self.assertTrue(pr._names_pr(words), words)
        for words in ("InferenceX", "`2e25e893`", "the aiter bump", "v0.5.9", "MI355X at 1.2x", "step 3", "approx 3",
                      "Proposal 5", "a PR review"):
            self.assertFalse(pr._names_pr(words), words)

    def test_words_that_begin_a_line_start_no_list_or_heading(self):
        for text, want in (("1. x", "1\\. x"), ("12) y", "12\\) y"), ("+ a", "\\+ a"), ("- a", "\\- a"),
                           ("= a", "\\= a"), ("# x", "\\# x"), ("> q", "&gt; q"), ("1.5 x", "1\\.5 x")):
            self.assertEqual(pr._esc(text, line_start=True), want, text)
        self.assertEqual(pr._esc("1. x"), "1. x")  # mid-line: the same words, no backslash shown

    def test_a_certain_cause_whose_evidence_code_could_not_read_is_medium(self):
        notes = {"k": {"why": {"confidence": "FACT", "text": "t", "disconfirming": "d"},
                       "prs": [{"repo": "a/b", "number": 1, "role": "cause", "confidence": "FACT", "note": ""}],
                       "evidence": ["https://github.com/a/b/pull/99999"]}}
        answers = {"1": pull(title="t", state="merged", merged_at="x"), "99999": pull(404)}
        with mock.patch("perf_report.gh_get", side_effect=lambda url, **_: answers[url.rsplit("/", 1)[1]]):
            out, dropped = pr.check_prs(notes, "t")
        self.assertEqual(out["k"]["why"]["confidence"], "MEDIUM")
        self.assertEqual(out["k"]["prs"][0]["confidence"], "MEDIUM")
        self.assertNotIn("evidence", out["k"])
        self.assertIn("k: a FACT cause whose evidence links code could not read is MEDIUM", dropped)

    def test_evidence_with_a_path_a_browser_would_follow_elsewhere_is_not_evidence(self):
        raw = {"events": {"E1": {"why": {"confidence": "FACT", "text": "t"}, "evidence": [
            "https://github.com/a/b/blob/../../../evil/repo/pull/9", "https://github.com/a/b/blob/s/./f.py"]}}}
        notes, dropped = pr.validate_analysis(raw, {"E1"})
        self.assertNotIn("evidence", notes["events"]["E1"])
        self.assertEqual(notes["events"]["E1"]["why"]["confidence"], "MEDIUM")

    def test_a_token_the_agent_read_is_never_published(self):
        token = "ghp_" + "A" * 36
        raw = {"summary": f"found {token}", "events": {"E1": {"why": {"confidence": "LOW", "text": f"url = https://{token}@github.com"},
                                                           "todo": token, "prs": [{"number": 1, "note": token}]}}}
        notes, _ = pr.validate_analysis(raw, {"E1"})
        self.assertNotIn(token, json.dumps(notes))
        self.assertIn("[redacted]", notes["summary"])


class TestHistory(unittest.TestCase):
    def test_the_day_of_an_image(self):
        self.assertEqual(pr.image_day("sglang-rocm:v0.5.23-rocm10-mi35x-20261105"), date(2026, 11, 5))
        self.assertEqual(pr.image_day("sglang-rocm:v0.5.23-rocm720-mi35x-20261105-0a1b2c3"), date(2026, 11, 5))
        for image in ("sglang:v0.5.22-rocm720-mi35x", "sglang-rocm:v0.5.23-rocm10-mi35x-20261341", "", None):
            self.assertIsNone(pr.image_day(image))

    def test_how_far_back_the_clone_must_reach(self):
        day = date(2026, 12, 21)
        ev = lambda old, new: {"old": {"images": old} if old is not None else None, "curve": {"images": new}}
        self.assertEqual(pr.history_since([ev(["x-rocm10-mi35x-20261201"], ["x-rocm10-mi35x-20261220"]),
                                           ev(None, ["x-rocm10-mi35x-20261210", "lmsysorg/sglang:v0.5.9"])], day),
                         date(2026, 11, 30))
        self.assertEqual(pr.history_since([ev(["x-rocm10-mi35x-20250101"], [])], day),
                         day - timedelta(days=pr.HISTORY_DAYS_MAX))  # at most this far
        self.assertIsNone(pr.history_since([ev(["lmsysorg/sglang:v0.5.9"], ["vllm/vllm-openai:v0.12.0"])], day))
        self.assertIsNone(pr.history_since([], day))

    @staticmethod
    def git(cwd, *args, env=None):
        import os
        import subprocess
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                              env={**os.environ, **(env or {})}).stdout

    def test_deepening_reaches_00_utc_of_the_day_and_never_cuts_the_clone(self):
        import subprocess
        def fetches(day):
            with mock.patch("subprocess.Popen", side_effect=subprocess.Popen) as popen:
                pr.deepen_clone(clone, day)
            return [c.args[0] for c in popen.call_args_list if "fetch" in c.args[0]]
        with tempfile.TemporaryDirectory() as d:
            origin = Path(d, "origin")
            origin.mkdir()
            self.git(origin, "init", "-q", "-b", "main")
            commit = lambda msg, stamp: self.git(origin, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                                                 "--allow-empty", "-m", msg,
                                                 env={"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp})
            for i, stamp in enumerate(("2026-11-25T12:00:00Z", "2026-11-28T23:00:00Z", "2026-11-29T01:00:00Z",
                                       "2026-11-30T12:00:00Z", "2026-12-05T12:00:00Z")):
                commit(f"c{i}", stamp)
            self.git(d, "clone", "-q", "--depth", "1", origin.as_uri(), "clone")
            clone = Path(d, "clone")
            self.assertEqual(len(fetches(date(2026, 11, 29))), 1)
            self.assertEqual(self.git(clone, "log", "--format=%s").split(), ["c4", "c3", "c2"])  # from 11-29 00:00 UTC
            # Another ref with a newer shallow tip says nothing about main: it is not fetched, so not cut.
            self.git(origin, "checkout", "-q", "--orphan", "side")
            commit("s0", "2026-12-01T12:00:00Z")
            commit("s1", "2026-12-06T12:00:00Z")
            self.git(clone, "fetch", "-q", "--depth", "1", "origin", "side")
            self.assertIn(self.git(clone, "rev-parse", "FETCH_HEAD").strip(),
                          (clone / ".git" / "shallow").read_text())
            self.assertEqual(fetches(date(2026, 11, 30)), [])  # a later day: main has it all
            self.assertEqual(self.git(clone, "log", "--format=%s").split(), ["c4", "c3", "c2"])
            self.assertEqual(len(fetches(date(2026, 11, 20))), 1)  # further back than main goes: all of it
            self.assertEqual(self.git(clone, "log", "--format=%s").split(), ["c4", "c3", "c2", "c1", "c0"])
            self.assertEqual(fetches(date(2026, 11, 29)), [])  # already that far

    def test_a_fetch_that_fails_or_hangs_leaves_the_clone_usable(self):
        import subprocess
        with tempfile.TemporaryDirectory() as d:
            git_dir = Path(d, ".git")
            git_dir.mkdir()
            (git_dir / "shallow").write_text("abc\n")
            too_short = subprocess.CompletedProcess([], 0, "", "")  # main has nothing from before the day
            failed = mock.Mock(returncode=128, pid=1)
            failed.wait.return_value = 128

            def popen(args, **kw):
                kw["stderr"].write(b"fatal: no such ref")
                self.assertTrue(kw["start_new_session"])
                return failed
            with mock.patch("perf_report._git_path", side_effect=lambda repo, name: git_dir / name), \
                    mock.patch("subprocess.run", return_value=too_short) as run, \
                    mock.patch("subprocess.Popen", side_effect=popen) as fetch, \
                    self.assertLogs(pr.log, "WARNING") as logs:
                pr.deepen_clone(Path(d), date(2026, 11, 30))
            self.assertEqual(run.call_args.args[0], ["git", "rev-list", "-1", "--before=2026-11-30T00:00:00Z", "HEAD"])
            self.assertEqual(run.call_args.kwargs["timeout"], 60)
            failed.wait.assert_called_once_with(timeout=pr.DEEPEN_TIMEOUT_SECS)
            self.assertEqual(fetch.call_args.args[0],
                             ["git", "fetch", "--quiet", "--shallow-since=2026-11-30T00:00:00Z", "origin", "main"])
            self.assertIn("fatal: no such ref", logs.output[0])
            # Past the timeout: SIGTERM to git's group (git removes its lock), and a lock left anyway is removed.
            for waits, signals in (([subprocess.TimeoutExpired("git", 600), 0], [False]),
                                   ([subprocess.TimeoutExpired("git", 600), subprocess.TimeoutExpired("git", 30), -9],
                                    [False, True])):
                (git_dir / "shallow.lock").write_text("")
                hung = mock.Mock(returncode=None)
                hung.wait.side_effect = waits
                hung.poll.return_value = waits[-1]
                with mock.patch("perf_report._git_path", side_effect=lambda repo, name: git_dir / name), \
                        mock.patch("subprocess.run", return_value=too_short), \
                        mock.patch("subprocess.Popen", return_value=hung), \
                        mock.patch("perf_report._stop_group") as stop, self.assertLogs(pr.log, "WARNING") as logs:
                    pr.deepen_clone(Path(d), date(2026, 11, 30))
                self.assertEqual([c.args for c in stop.call_args_list], [(hung, k) for k in signals])
                self.assertEqual(hung.wait.call_args_list,  # every wait has its bound
                                 [mock.call(timeout=pr.DEEPEN_TIMEOUT_SECS)] + [mock.call(timeout=30)] * len(signals))
                self.assertFalse((git_dir / "shallow.lock").exists())
                self.assertIn("stopped after 600 s", logs.output[0])
            # git outlived even SIGKILL (a disk that does not answer): its lock is its own.
            (git_dir / "shallow.lock").write_text("")
            stuck = mock.Mock(returncode=None)
            stuck.wait.side_effect = subprocess.TimeoutExpired("git", 30)
            stuck.poll.return_value = None
            with mock.patch("perf_report._git_path", side_effect=lambda repo, name: git_dir / name), \
                    mock.patch("subprocess.run", return_value=too_short), \
                    mock.patch("subprocess.Popen", return_value=stuck), \
                    mock.patch("perf_report._stop_group"), self.assertLogs(pr.log, "WARNING"):
                pr.deepen_clone(Path(d), date(2026, 11, 30))
            self.assertTrue((git_dir / "shallow.lock").exists())
            self.assertEqual(stuck.wait.call_args_list,
                             [mock.call(timeout=pr.DEEPEN_TIMEOUT_SECS), mock.call(timeout=30), mock.call(timeout=30)])
            # git cannot tell how far main goes: no fetch.
            with mock.patch("perf_report._git_path", side_effect=lambda repo, name: git_dir / name), \
                    mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 128, "", "bad HEAD")), \
                    mock.patch("subprocess.Popen") as fetch, self.assertLogs(pr.log, "WARNING") as logs:
                pr.deepen_clone(Path(d), date(2026, 11, 30))
            fetch.assert_not_called()
            self.assertIn("bad HEAD", logs.output[0])

    def test_stopping_git_stops_its_helpers_too(self):
        proc = mock.Mock(pid=4321)
        with mock.patch.object(pr.os, "killpg", create=True) as killpg, \
                mock.patch("signal.SIGKILL", 9, create=True), mock.patch("signal.SIGTERM", 15):
            pr._stop_group(proc)
            pr._stop_group(proc, kill=True)
            killpg.side_effect = ProcessLookupError
            pr._stop_group(proc)  # gone already
        self.assertEqual([c.args for c in killpg.call_args_list], [(4321, 15), (4321, 9), (4321, 15)])

    @unittest.skipUnless(hasattr(__import__("os"), "killpg"), "process groups are POSIX")
    def test_a_helper_holding_the_pipe_is_stopped_with_git(self):
        import os
        import subprocess
        import time
        proc = subprocess.Popen(["sh", "-c", "sleep 60 & echo $!; wait"], stdout=subprocess.PIPE, text=True,
                                start_new_session=True)
        helper = int(proc.stdout.readline())
        pr._stop_group(proc)
        proc.wait(timeout=10)
        proc.stdout.close()
        for _ in range(100):
            try:
                os.kill(helper, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail("the helper outlived git")


class TestAnalysis(unittest.TestCase):
    TODAY, YESTERDAY = TestRun.TODAY, TestRun.YESTERDAY
    DAY = date(2026, 12, 21)

    def analyze(self, store, agent):
        with mock.patch("perf_report.infx_get", FakeInferenceX(self.TODAY, self.YESTERDAY)), \
                mock.patch("perf_report.run_analysis_agent", agent):
            return pr.analyze(store, self.DAY)

    def test_the_agent_gets_the_changes_and_its_notes_go_by_change(self):
        with tempfile.TemporaryDirectory() as d:
            agent = mock.Mock(return_value={"summary": "s", "events": {"E1": {"todo": "t"}, "E5": {"todo": "u"}}})
            record = self.analyze(pr.LocalReportStore(d), agent)
            context, day, since, history = agent.call_args.args
            self.assertEqual((sorted(context), day, since), (["events.md", "report.md"], "2026-12-21", "2026-12-20"))
            self.assertTrue(history is None or self.DAY - timedelta(days=pr.HISTORY_DAYS_MAX) <= history < self.DAY)
            self.assertIn("## E1 · low · Muse-Spark-Open · Agentic FP4 · MI355X SGLang (draft model)", context["events.md"])
            self.assertIn("MI355X retune: https://github.com/SemiAnalysisAI/InferenceX/actions/runs/r2", context["events.md"])
            self.assertIn("## Perf impact", context["report.md"])
            [key] = record["fps"]
            self.assertTrue(key.startswith("updated|Muse-Spark-Open|"))
            self.assertEqual(record["raw"], {"summary": "s", "events": {key: {"todo": "t"}}})
            self.assertEqual(record["dropped"], ["E5: not a change the agent was asked about"])
            self.assertNotIn("error", record)
            self.assertFalse(list(Path(d).iterdir()))  # the analysis writes nothing

    def test_no_change_asks_no_agent(self):
        with tempfile.TemporaryDirectory() as d:
            store = pr.LocalReportStore(d)
            store.put(pr.STATE_FILE, pr.with_snapshot({}, {"date": "2026-12-20", "curves": pr.build_curves(
                MUSE, self.TODAY["Muse-Spark-Open"])}), None, "seed")
            agent = mock.Mock()
            record = self.analyze(store, agent)
            agent.assert_not_called()
            self.assertEqual((record["fps"], record.get("error")), ({}, None))

    def test_an_agent_that_did_not_work_is_an_error(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIn("no inferencex-analysis block", self.analyze(pr.LocalReportStore(d), mock.Mock(return_value=None))["error"])
            with mock.patch.dict("os.environ", {"GH_PAT": "SECRETVALUE123"}):
                record = self.analyze(pr.LocalReportStore(d), mock.Mock(side_effect=RuntimeError("401 SECRETVALUE123")))
            self.assertEqual(record["error"], "RuntimeError: 401 [redacted]")
            self.assertIn("has no events object", self.analyze(pr.LocalReportStore(d), mock.Mock(return_value={"x": 1}))["error"])

    def test_the_report_step_checks_the_notes_again_and_matches_them_to_their_change(self):
        record = {"day": "2026-12-21", "fps": {"k1": "f1", "k2": "f2"}, "skipped": ["k3"], "dropped": ["E9: x"],
                  "raw": {"summary": "s @a", "events": {"k1": {"todo": "t", "prs": [{"repo": "a/b", "pr": 1}]},
                                                       "zz": {"todo": "u"}}}}
        with mock.patch("perf_report.gh_get", return_value=pull(title="T", state="open")):
            a = pr.analysis_notes(record, self.DAY, "t")
        self.assertEqual(a["notes"], {"k1": {"todo": "t", "fp": "f1", "prs": [
            {"repo": "a/b", "number": 1, "role": "related", "confidence": "SPECULATION", "note": "", "title": "T",
             "state": "open"}]}})
        self.assertEqual((a["summary"], a["skipped"], a["asked"], a["error"]), ("s @\u200ba", ["k3"], ["k1", "k2"], ""))
        self.assertEqual(a["dropped"], ["E9: x", "zz: not a change the agent was asked about"])
        self.assertEqual(pr.analysis_notes(None, self.DAY, "t"), {"error": "the analysis step left no record"})
        self.assertIn("not of 2026-12-21", pr.analysis_notes({**record, "day": "2026-12-20"}, self.DAY, "t")["error"])
        self.assertEqual(pr.analysis_notes({**record, "error": "boom"}, self.DAY, "t")["error"], "boom")

    def test_a_record_of_any_shape_is_read_without_a_crash(self):
        base = {"day": "2026-12-21", "fps": {"k1": "f1"}, "raw": {"events": {"k1": {"todo": "t"}}}}
        for odd in ({"skipped": 5}, {"dropped": 7}, {"fps": ["k1"]}, {"fps": {"k1": 3}}, {"raw": [1]},
                    {"raw": {"events": {"k1": "x"}, "summary": {"a": 1}}}, {"day": ["x"]}, {"error": 5}):
            with mock.patch("perf_report.gh_get", return_value=pull(404)):
                a = pr.analysis_notes({**base, **odd}, self.DAY, "t")
            self.assertIsInstance(a, dict, odd)

    def test_a_pr_link_in_the_summary_is_read_too(self):
        record = {"day": "2026-12-21", "fps": {"k1": "f1"},
                  "raw": {"summary": "[#7](https://github.com/a/b/pull/7) moved it", "events": {"k1": {"todo": "t"}}}}
        with mock.patch("perf_report.gh_get", return_value=pull(404)):
            a = pr.analysis_notes(record, self.DAY, "t")
        self.assertEqual(a["summary"], "a/b\\#\u200b7 (no such PR) moved it")
        self.assertIn("the link to a/b#7: no such PR", a["dropped"])

    def test_changes_past_the_limit_are_not_asked_about(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(pr, "ANALYSIS_EVENTS_MAX", 0):
            agent = mock.Mock()
            record = self.analyze(pr.LocalReportStore(d), agent)
        agent.assert_not_called()
        self.assertEqual(record["fps"], {})
        self.assertEqual(len(record["skipped"]), 1)
        self.assertTrue(record["skipped"][0].startswith("updated|Muse-Spark-Open|"))

    def test_the_agent_is_asked_with_its_task_and_a_timed_out_draft_is_no_answer(self):
        block = "```json inferencex-analysis\n{\"summary\": \"s\", \"events\": {}}\n```\n"
        with mock.patch("utils.claude_code_analyze", return_value=block) as cc, \
                mock.patch("utils.ensure_sglang_repo", return_value=Path("sg")), \
                mock.patch("perf_report.deepen_clone") as deepen:
            self.assertEqual(pr.run_analysis_agent({"events.md": "e", "report.md": "r"}, "2026-12-21", "2026-12-20",
                                                   date(2026, 11, 27)), {"summary": "s", "events": {}})
        deepen.assert_called_once_with(Path("sg"), date(2026, 11, 27))  # before the agent, by code
        kw = cc.call_args.kwargs
        self.assertEqual(kw["prompt"], "Task: InferenceX Daily Analysis\nDate: 2026-12-21\nSince: 2026-12-20\n"
                                       "Context: .ci-context/events.md\nContext: .ci-context/report.md\n"
                                       "Source: current directory\nGitHub API: gh-read (token $GH_PAT)")
        self.assertEqual((kw["work_dir"], kw["output_must_contain"], kw["timeout_secs"]),
                         (Path("sg"), "```json inferencex-analysis", pr.ANALYSIS_TIMEOUT_SECS))
        with mock.patch("utils.claude_code_analyze", return_value=block + "\n*Note: agent timed out after 2400s*"), \
                mock.patch("utils.ensure_sglang_repo", return_value=Path("sg")):
            with self.assertRaises(RuntimeError):
                pr.run_analysis_agent({}, "2026-12-21", "2026-12-20")


class TestRenderImpact(unittest.TestCase):
    def render(self, found, analysis, vs_now=None, vs_was=None):
        data = {"labels": LABELS, "models": [MUSE], "unread": [], "curves": {}}
        return pr.render_report(date(2026, 12, 21), data, {"date": "2026-12-20", "curves": {}}, found,
                                vs_now or {}, vs_was or {}, [], {}, {}, analysis)

    def test_the_changes_by_priority_with_the_notes_written_on_them(self):
        found = [change("mi355x", 100, 85), change("b200", 100, 101)]
        e = pr.events(found, {}, {}, pr._order([MUSE]))[0]
        note = {"fp": e["fp"], "why": {"confidence": "MEDIUM", "text": "w", "disconfirming": "d"}, "todo": "t",
                "prs": [{"repo": "sgl-project/sglang", "number": 9, "role": "cause", "confidence": "MEDIUM",
                         "note": "n", "title": "[Perf] a|b", "state": "merged"}],
                "evidence": ["https://github.com/sgl-project/sglang/pull/9"]}
        asked = [x["event"] for x in pr.events(found, {}, {}, pr._order([MUSE]))]
        body = self.render(found, {"notes": {e["event"]: note}, "summary": "The day.", "skipped": [], "asked": asked,
                                   "error": ""})
        impact = body.split("## Perf impact")[1].split("## Changes since")[0]
        self.assertIn("**Today:** The day.", impact)
        self.assertIn("### High priority (1)", impact)
        self.assertIn("- **Muse-Spark-Open · Agentic FP4 · MI355X SGLang (draft model)**: **▼ -15.0%** at equal "
                      "interactivity (10–20 tok/s/user)\n  - *Ranked high:* MI355X throughput -15.0%\n"
                      "  - **Why** [MEDIUM]: w *Against it:* d\n"
                      "  - **PRs**: [sglang#9](https://github.com/sgl-project/sglang/pull/9) *\\[Perf\\] a\\|b* "
                      "(merged, cause, MEDIUM): n\n  - **To do**: t\n"
                      "  - Evidence: [1](https://github.com/sgl-project/sglang/pull/9)", impact)
        self.assertIn("<details><summary><b>Low priority (1)</b></summary>", impact)
        self.assertIn("code read every PR it names or links", impact)
        self.assertNotIn("Not analysed", impact)
        self.assertIn("by the analysis agent, checked by code", body)

    def test_a_note_on_a_curve_that_changed_again_is_left_out(self):
        found = [change("mi355x", 100, 85)]
        e = pr.events(found, {}, {}, pr._order([MUSE]))[0]
        body = self.render(found, {"notes": {e["event"]: {"fp": "old", "todo": "stale"}}, "skipped": [], "error": ""})
        self.assertNotIn("stale", body)
        self.assertIn("1 of the agent's notes were on curves that changed again", body)

    def test_an_agent_that_did_not_work_is_said_and_the_facts_still_go_out(self):
        found = [change("mi355x", 100, 85)]
        body = self.render(found, {"error": "the analysis step left no record"})
        self.assertIn("The Claude Code agent did not work", body)
        self.assertIn("`the analysis step left no record`", body)
        self.assertIn("### High priority (1)", body)

    def test_without_an_agent_the_report_claims_none(self):
        found = [change("mi355x", 100, 85)]
        e = pr.events(found, {}, {}, pr._order([MUSE]))[0]
        body = self.render(found, None)
        self.assertNotIn("analysis agent", body)
        self.assertIn("by code only", body)
        skipped = self.render(found, {"notes": {}, "skipped": [e["event"]], "asked": [], "error": ""})
        self.assertIn("Not analysed: the agent is asked about at most 20 changes a day.", skipped)
        self.assertNotIn("## Perf impact", self.render([], {"notes": {}, "error": ""}))

    def test_a_change_that_came_after_the_analysis_says_so(self):
        first, late = change("mi355x", 100, 85), change("mi355x", 100, 80, fw="vllm")
        evs = pr.events([first, late], {}, {}, pr._order([MUSE]))
        asked = [e["event"] for e in evs if e["key"] == first["key"]]
        body = self.render([first, late], {"notes": {}, "skipped": [], "asked": asked, "error": ""})
        self.assertEqual(body.count("Not analysed: the change was not there yet when the analysis step read InferenceX."), 1)
        self.assertIn("MI355X vLLM (draft model)**: **▼ -20.0%** at equal interactivity (10–20 tok/s/user)\n"
                      "  - *Ranked high:* MI355X throughput -20.0%\n  - Not analysed: the change was not there yet", body)
        # When the agent did not work, the notice says it all.
        failed = self.render([first, late], {"error": "boom"})
        self.assertNotIn("Not analysed", failed)

    def test_what_code_left_out_is_plain_words(self):
        found = [change("mi355x", 100, 85)]
        e = pr.events(found, {}, {}, pr._order([MUSE]))[0]
        body = self.render(found, {"notes": {}, "summary": "", "skipped": [], "asked": [e["event"]], "error": "",
                                   "dropped": ["the link to a/b#2: no such PR", "a link to https://evil.example/x: "
                                               "not GitHub", "</details><img src=x> [y](https://evil.example)",
                                               "1. E1: x", "- E2: y", "+ E3: z"]})
        fold = body[body.index("What code left out"):]
        fold = fold[fold.index("</summary>") + len("</summary>"):]
        fold = fold[:fold.index("</details>")]
        self.assertIn("- the link to a/b\\#\u200b2: no such PR", fold)
        self.assertIn("https:\u200b//evil.example/x", fold)
        self.assertNotRegex(fold, r"(?<!\\)<")  # every < escaped: no HTML of the agent's
        self.assertIn("&lt;/details&gt;&lt;img src=x&gt;", fold)
        self.assertNotIn("](https://evil.example)", fold)
        for line in ("- 1\\. E1: x", "- \\- E2: y", "- \\+ E3: z"):  # each its own item, with no list inside
            self.assertIn(f"\n{line}\n", fold)

    def test_notes_too_long_for_an_issue_go_and_the_facts_stay(self):
        with tempfile.TemporaryDirectory() as d:
            store = pr.LocalReportStore(d)
            with mock.patch("perf_report.infx_get", FakeInferenceX(TestRun.TODAY, TestRun.YESTERDAY)), \
                    mock.patch("perf_report.take_screenshots", side_effect=shots):
                g = pr.gather(store, date(2026, 12, 21))
                [e] = pr.events(g["found"], g["vs"], g["vs_before"], pr._order(g["data"]["models"]))
                note = {"fp": e["fp"], "todo": "\U0001F600" * 70_000}  # 280 KB
                out = pr.run(store, date(2026, 12, 21), publish=lambda body: 7, analysis={
                    "notes": {e["event"]: note}, "summary": "s", "skipped": [], "asked": [e["event"]], "error": ""})
        self.assertLessEqual(len(out["body"].encode()), pr.GITHUB_ISSUE_BODY_MAX_BYTES)
        self.assertIn("its notes made the report longer than an issue takes", out["body"])
        self.assertIn("Low priority (1)", out["body"])
        self.assertNotIn("\U0001F600", out["body"])
        self.assertTrue(out["analysis_error"])

    def test_a_live_rerun_after_the_next_days_report_reads_its_own_day(self):
        # 12-21's run re-run on 12-22, after 12-22's report saved its snapshot: as of 12-21, not now.
        with tempfile.TemporaryDirectory() as d:
            store = pr.LocalReportStore(d)
            state = {}
            for day in ("2026-12-20", "2026-12-22"):
                state = pr.with_snapshot(state, {"date": day, "curves": pr.build_curves(MUSE, TestRun.YESTERDAY["Muse-Spark-Open"])})
            store.put(pr.STATE_FILE, state, None, "seed")
            fake = FakeInferenceX(TestRun.TODAY, TestRun.YESTERDAY)
            with mock.patch("perf_report.infx_get", fake), self.assertLogs(pr.log, "INFO") as logs:
                g = pr.gather(store, date(2026, 12, 21), as_of=False)
            self.assertTrue(g["as_of"])
            self.assertTrue(all("date" in params for path, params in fake.calls if path == "benchmarks"))
            self.assertIn("the report of a later day is out", "\n".join(logs.output))
            fake = FakeInferenceX(TestRun.TODAY, TestRun.YESTERDAY)
            with mock.patch("perf_report.infx_get", fake):  # no later report: live, as asked
                self.assertFalse(pr.gather(store, date(2026, 12, 22), as_of=False)["as_of"])
            self.assertFalse(any("date" in params for path, params in fake.calls if path == "benchmarks"))

    def test_no_change_no_analysis_failure(self):
        with tempfile.TemporaryDirectory() as d:
            store = pr.LocalReportStore(d)
            store.put(pr.STATE_FILE, pr.with_snapshot({}, {"date": "2026-12-20", "curves": pr.build_curves(
                MUSE, TestRun.TODAY["Muse-Spark-Open"])}), None, "seed")
            with mock.patch("perf_report.infx_get", FakeInferenceX(TestRun.TODAY, None)), \
                    mock.patch("perf_report.take_screenshots", side_effect=shots):
                out = pr.run(store, date(2026, 12, 21), publish=lambda body: 7,
                             analysis={"error": "the analysis step left no record"})
        self.assertEqual(out["analysis_error"], "")
        self.assertNotIn("did not work", out["body"])

    def test_a_deprecated_workload_is_said_and_ranked_low(self):
        ergo = OPTIONS["models"][0]
        rows_1k = [row(20, model="ergo", scenario="1k/1k", x=10, y=100), row(21, model="ergo", scenario="1k/1k", x=20, y=50)]
        old = pr.build_curves({**ergo, "deprecatedScenarios": []}, rows_1k)
        with tempfile.TemporaryDirectory() as d:
            store = pr.LocalReportStore(d)
            store.put(pr.STATE_FILE, pr.with_snapshot({}, {"date": "2026-12-20", "curves": {
                **pr.build_curves(MUSE, TestRun.TODAY["Muse-Spark-Open"]), **old}}), None, "seed")
            with mock.patch("perf_report.infx_get", FakeInferenceX({**TestRun.TODAY, "Ergo": rows_1k}, None)), \
                    mock.patch("perf_report.take_screenshots", side_effect=shots):
                out = pr.run(store, date(2026, 12, 21), publish=lambda body: 7)
        self.assertIn("InferenceX deprecated the workload", out["body"])
        self.assertNotIn("### High priority", out["body"])
        self.assertIn("Low priority (1)", out["body"])


class TestMainAnalysis(TestMain):
    def test_the_analysis_step_writes_its_record_and_fails_with_the_agent(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d, "a.json")
            with mock.patch("perf_report.analyze", return_value={"day": "2026-12-21", "fps": {}}) as analyze:
                rc, run, ensure = self.main(["--analyze", str(out)])
            self.assertEqual((rc, analyze.call_args.kwargs["as_of"]), (0, False))
            run.assert_not_called()
            ensure.assert_not_called()
            self.assertEqual(json.loads(out.read_text()), {"day": "2026-12-21", "fps": {}})
            with mock.patch("perf_report.analyze", return_value={"day": "2026-12-21", "error": "x"}):
                self.assertEqual(self.main(["--analyze", str(out)])[0], 1)

    def test_the_report_shows_the_record_and_fails_after_posting_when_the_agent_did_not_work(self):
        with tempfile.TemporaryDirectory() as d:
            missing = str(Path(d, "none.json"))
            ok = {"body": "", "issue": 3, "errors": {}, "charts": 1, "tried": 0, "analysis_error": ""}
            rc, run, _ = self.main(["--analysis", missing], {**ok, "analysis_error": "the analysis step left no record"})
            self.assertEqual(rc, 1)
            self.assertEqual(run.call_args.kwargs["analysis"], {"error": "the analysis step left no record"})
            self.assertTrue(run.call_args.kwargs["publish"])
            Path(d, "a.json").write_text(json.dumps({"day": "2026-12-21", "fps": {}}))
            rc, run, _ = self.main(["--analysis", str(Path(d, "a.json"))], ok)
            self.assertEqual((rc, run.call_args.kwargs["analysis"]["error"]), (0, ""))
            self.assertIsNone(self.main([], ok)[1].call_args.kwargs["analysis"])
        with self.assertRaises(SystemExit):
            self.main(["--analyze", "a", "--analysis", "b"])

    def test_a_record_that_cannot_be_read_is_the_agents_failure_not_the_reports(self):
        ok = {"body": "", "issue": 3, "errors": {}, "charts": 1, "tried": 0, "analysis_error": ""}
        with tempfile.TemporaryDirectory() as d:
            Path(d, "dir.json").mkdir()  # what an agent's runner could leave in its place
            _, run, _ = self.main(["--analysis", str(Path(d, "dir.json"))], ok)
            self.assertEqual(run.call_args.kwargs["analysis"], {"error": "the analysis step left no record"})
            big = Path(d, "big.json")
            big.write_text("x")
            with mock.patch.object(pr, "ANALYSIS_RECORD_MAX_BYTES", 0):
                _, run, _ = self.main(["--analysis", str(big)], ok)
            self.assertEqual(run.call_args.kwargs["analysis"], {"error": "the analysis step left no record"})
            Path(d, "a.json").write_text(json.dumps({"day": "2026-12-21"}))
            with mock.patch("perf_report.analysis_notes", side_effect=KeyError("x")):
                _, run, _ = self.main(["--analysis", str(Path(d, "a.json"))], ok)
            self.assertEqual(run.call_args.kwargs["analysis"], {"error": "its record could not be read (KeyError)"})
            # Small, yet too deep for json to read (RecursionError, not a ValueError).
            Path(d, "deep.json").write_text("[" * 200_000 + "]" * 200_000)
            _, run, _ = self.main(["--analysis", str(Path(d, "deep.json"))], ok)
            self.assertEqual(run.call_args.kwargs["analysis"], {"error": "the analysis step left no record"})


VENDORS = {"mi355x": "AMD", "mi300x": "AMD", "b200": "NVIDIA", "b300": "NVIDIA", "gb200": "NVIDIA", "tpuv7": "Google",
           "sn50": "SambaNova", "jalapeno": "OpenAI", "newchip": "Acme"}
CLABELS = {"gpu": {"mi355x": "MI355X", "mi300x": "MI300X", "sn50": "SN50", "jalapeno": "OpenAI Jalapeño",
                   "newchip": "New Chip"},
           "framework": {"gpt-ada": "GPT-Ada²", "tilert": "TileRT³"}, "precision": {"fp4": "FP4", "fp8": "FP8"},
           "vendor": VENDORS}


def cline(chip, engine, front, precision="fp4", spec="mtp", day="2026-12-20", ids=("1",)):
    return {"chip": chip, "engine": engine, "spec": spec, "precision": precision, "date": day, "ids": list(ids),
            "deploy": ["single-node"], "front": [list(p) for p in front]}


def clines(*lines):
    return {pc.line_key(x["chip"], x["engine"], x["spec"], x["precision"]): x for x in lines}


class TestCompareValues(unittest.TestCase):
    def test_a_value_is_read_in_log_log_with_a_bound_below_and_none_above(self):
        front = [[100, 1000], [400, 250]]
        self.assertAlmostEqual(pc.value_at(front, 200)[0], 500)  # linear would say 750
        self.assertFalse(pc.value_at(front, 200)[1])
        self.assertEqual(pc.value_at(front, 100), (1000, False))
        self.assertEqual(pc.value_at(front, 400), (250, False))
        self.assertEqual(pc.value_at(front, 50), (1000, True))
        self.assertIsNone(pc.value_at(front, 401))
        self.assertIsNone(pc.value_at([], 100))

    def test_a_chip_is_its_best_line_a_bound_on_its_raw_value_never_a_merged_front(self):
        lines = clines(cline("b200", "vllm", [[100, 1000], [400, 250]]), cline("b200", "dynamo-sglang", [[300, 900]]),
                       cline("b300", "vllm", [[10, 9999]]), cline("tpuv7", "sglang", [[200, 10]]),
                       cline("tpuv7", "trt", [[200, 30]]), cline("tpuv7", "vllm", [[200, 20]]))
        v = pc.chip_value(lines, "b200", 200)
        self.assertEqual((v["value"], v["bound"], v["key"]), (900, True, "b200|dynamo-sglang|mtp|fp4"))
        v = pc.chip_value(lines, "b200", 200, "vllm")
        self.assertEqual((round(v["value"], 6), v["bound"]), (500, False))
        self.assertEqual(pc.chip_value(lines, "tpuv7", 200)["value"], 30)  # neither its first line nor its last
        self.assertIsNone(pc.chip_value(lines, "b300", 200))
        self.assertIsNone(pc.chip_value(lines, "gb200", 200))

    def test_families_and_labels(self):
        self.assertEqual([pc.family(e) for e in ("dynamo-sglang", "vllm-disagg", "mooncake-atom", "tokenspeed", "trt", "gpt-ada")],
                         ["sglang", "vllm", "atom", "tokenspeed", "trt", "gpt-ada"])
        self.assertEqual([pc.family_label(f, CLABELS) for f in ("sglang", "atom", "gpt-ada", "tilert", "x")],
                         ["SGLang", "ATOM", "GPT-Ada", "TileRT", "x"])
        self.assertEqual(pc.chip_label("abc", CLABELS), "ABC")

    def test_the_interactivity_is_the_setting_else_the_last_reports_else_the_highest_measured(self):
        far = clines(cline("mi355x", "vllm", [[80, 100], [160, 50]]))
        self.assertEqual(pc.compare_at("Ergo", far), pc.COMPARE_AT["Ergo"])
        self.assertEqual(pc.compare_at("GLM-9", far), 150)
        self.assertEqual(pc.compare_at("GLM-9", far, 75), 75)
        self.assertEqual(pc.compare_at("GLM-9", clines(cline("mi355x", "vllm", [[300, 5]]))), 100)  # bounds only
        self.assertEqual(pc.compare_at("GLM-9", {}), 100)

    def test_the_marks_of_a_ratio(self):
        def v(value, bound=False):
            return {"value": value, "bound": bound, "key": "k"}
        self.assertEqual([pc.ratio_cell(a, b) for a, b in ((v(3), v(2)), (v(3, True), v(2)), (v(3), v(2, True)),
                                                           (v(3, True), v(2, True)), (None, v(2)), (v(3), None))],
                         ["1.50x", "≥1.50x", "≤1.50x", "~1.50x", "—", "—"])
        self.assertEqual([pc.throughput_text(x) for x in (v(26_849), v(120_542, True), v(1_234_000), v(999_600), v(812), None)],
                         ["27k", "≥121k", "1.23M", "1.00M", "812", "—"])
        self.assertEqual([pc.throughput_text(v(y)) for y in (2_555, 9_949, 9_950, 999.6)], ["2.6k", "9.9k", "10k", "1.0k"])

    def test_the_tables_cells_and_the_previews_it_shows(self):
        lines = clines(cline("mi355x", "gpt-ada", [[100, 600]]), cline("mi355x", "sglang", [[100, 300]]),
                       cline("b200", "vllm", [[100, 400]]), cline("tpuv7", "vllm", [[100, 500]]),
                       cline("sn50", "vllm", [[200, 300]]), cline("jalapeno", "x", [[100, 1200]]),
                       cline("newchip", "x", [[50, 1]]), cline("mi300x", "vllm", [[100, 100]]))
        row = pc.compare_model(lines, 100, CLABELS)
        cells = pc.table_cells(row, lines, CLABELS)
        self.assertEqual(cells["fastest"], "GPT-Ada\n600 tok/s/chip")
        self.assertEqual((cells["x"], cells["sglang"]), ("100 tok/s/user", "0.50x"))
        self.assertEqual((cells["chips"]["b200"], cells["chips"]["b300"], cells["chips"]["tpuv7"]), ("1.50x", "—", "1.20x"))
        self.assertEqual(cells["others"], "Jalapeño 0.50x; SN50 ≤2.00x")  # no AMD chip, none out of reach
        self.assertEqual(pc.preview_names([(row, lines)], CLABELS), ["MI355X (GPT-Ada)", "TPUV7", "OpenAI Jalapeño"])
        alone = clines(cline("mi355x", "vllm", [[100, 600]]))
        cells = pc.table_cells(pc.compare_model(alone, 100, CLABELS), alone, CLABELS)
        self.assertEqual((cells["sglang"], cells["others"]), ("no SGLang", "—"))
        cells = pc.table_cells(pc.compare_model(alone, 200, CLABELS), alone, CLABELS)
        self.assertEqual(cells["fastest"], "—")  # MI355X has nothing that far


class TestSinceLastTime(unittest.TestCase):
    DAY = date(2026, 12, 24)

    def since(self, before, now, x=100):
        old = pc.compare_record("GLM-9", clines(*before), VENDORS, x) if before is not None else None
        lines = clines(*now)
        return pc.since_last_time("GLM-9", pc.compare_model(lines, x, CLABELS), lines, old, self.DAY, CLABELS)

    def test_new_results_of_every_amd_chip_and_the_changes_of_mi355x(self):
        old = [cline("mi355x", "sglang", [[100, 1000]], day="2026-12-20"), cline("mi355x", "sglang", [[100, 900]], "fp8")]
        now = [cline("mi355x", "sglang", [[100, 896]], day="2026-12-24", ids=("2",)),
               cline("mi355x", "sglang", [[100, 800]], "fp8", day="2026-12-23", ids=("3",)),
               cline("mi300x", "sglang", [[100, 90]], "fp8", day="2026-12-23", ids=("4",)),
               cline("mi355x", "tokenspeed", [[100, 700]], day="2026-12-22", ids=("5",))]
        s = self.since(old, now)
        self.assertEqual(s["bullets"], ["GLM-9: new MI300X SGLang results (FP8 12-23)",
                                        "GLM-9: new MI355X SGLang results (FP4 12-24, FP8 12-23)",
                                        "GLM-9: new MI355X TokenSpeed results (FP4 12-22)"])
        self.assertEqual(s["cell"], "MI355X SGLang -10%; new MI355X SGLang results (12-24); "
                                    "new MI355X TokenSpeed results (12-22)")
        self.assertFalse(s["warned"])

    def test_a_model_of_one_precision_gets_the_date_only(self):
        s = self.since([], [cline("mi355x", "sglang", [[100, 10]], day="2026-12-22")])
        self.assertEqual(s["bullets"], ["GLM-9: new MI355X SGLang results (12-22)"])

    def test_the_change_threshold(self):
        for now, cell in ((994, "no change"), (1015, "no change"), (978, "MI355X SGLang -2%"), (1050, "MI355X SGLang +5%")):
            # The same row ids: a row InferenceX revised in place counts too.
            s = self.since([cline("mi355x", "sglang", [[100, 1000]])], [cline("mi355x", "sglang", [[100, now]])])
            self.assertEqual(s["cell"], cell, now)

    def test_other_chips_changes_come_after_mi355x_and_need_the_same_interactivity(self):
        sg = cline("mi355x", "sglang", [[100, 1000]])
        old = [sg, cline("b200", "vllm", [[100, 100]]), cline("gb200", "vllm", [[100, 100]]), cline("sn50", "vllm", [[100, 100]])]
        now = [{**sg, "front": [[100, 900]]}, cline("b200", "vllm", [[100, 99]]), cline("gb200", "vllm", [[100, 92]]),
               cline("sn50", "vllm", [[100, 120]])]
        self.assertEqual(self.since(old, now)["cell"], "MI355X SGLang -10%; GB200 -8%; SN50 +20%")
        lines = clines(*now)
        other_x = pc.compare_record("GLM-9", clines(*old), VENDORS, 75)
        s = pc.since_last_time("GLM-9", pc.compare_model(lines, 100, CLABELS), lines, other_x, self.DAY, CLABELS)
        self.assertEqual(s["cell"], "MI355X SGLang -10%")

    def test_a_change_of_or_to_a_lower_bound_is_marked(self):
        def b300(x, y):
            return cline("b300", "vllm", [[x, y]])
        sg = cline("mi355x", "sglang", [[100, 1000]])
        for before, now, text in ((b300(200, 100), b300(200, 120), "B300 ~+20%"), (b300(100, 100), b300(200, 80), "B300 ≥-20%"),
                                  (b300(200, 100), b300(100, 120), "B300 ≤+20%")):
            self.assertEqual(self.since([sg, before], [sg, now])["cell"], text)
        self.assertEqual(self.since([sg], [{**sg, "front": [[150, 900]]}])["cell"], "MI355X SGLang ≥-10%")

    def test_whether_mi355x_changed_and_a_family_withdrawn(self):
        sg, vllm = cline("mi355x", "sglang", [[100, 1000]]), cline("mi355x", "vllm", [[100, 500]])
        self.assertFalse(self.since([sg], [sg])["changed"])
        s = self.since([sg, cline("b200", "vllm", [[100, 10]])], [sg, cline("b200", "vllm", [[100, 20]])])
        self.assertEqual((s["cell"], s["changed"]), ("B200 +100%", False))
        s = self.since([sg], [{**sg, "front": [[100, 800]]}])
        self.assertEqual((s["bullets"], s["cell"], s["changed"]), ([], "MI355X SGLang -20%", True))
        s = self.since([sg, vllm], [sg])
        self.assertEqual((s["cell"], s["changed"]), ("MI355X vLLM results withdrawn", True))

    def test_the_warnings_repeat_while_they_hold(self):
        vllm = cline("mi355x", "vllm", [[100, 10]], day="2026-12-09")
        s = self.since([vllm], [vllm])
        self.assertEqual((s["bullets"], s["cell"], s["warned"]),
                         (["GLM-9: ⚠ no SGLang results on MI355X yet"], "no change", True))
        old_sg = cline("mi355x", "sglang", [[100, 9]], day="2026-12-09")
        self.assertEqual(self.since([old_sg], [old_sg])["bullets"],
                         ["GLM-9: ⚠ the newest SGLang result is from 12-09, 15 days ago"])
        self.assertEqual(self.since([], [{**old_sg, "date": "2026-12-10"}])["warned"], False)  # 14 days
        newer = {**vllm, "engine": "tokenspeed", "date": "2026-12-22"}
        self.assertEqual(self.since([old_sg, newer], [old_sg, newer])["bullets"],
                         ["GLM-9: ⚠ the newest SGLang result is from 12-09, 15 days ago; TokenSpeed has one from 12-22"])
        ada = [cline("mi355x", "gpt-ada", [[100, 99]]), cline("mi355x", "sglang", [[100, 9]])]
        self.assertEqual(self.since(ada, ada)["bullets"],
                         ["GLM-9: ⚠ InferenceX marks GPT-Ada, the fastest engine on MI355X here, as a preview that may "
                          "still change"])

    def test_every_result_of_a_model_new_to_inferencex_is_new(self):
        lines = clines(cline("mi355x", "sglang", [[100, 10]], day="2026-12-23"))
        s = pc.since_last_time("GLM-9", pc.compare_model(lines, 100, CLABELS), lines, pc.empty_record(), self.DAY, CLABELS)
        self.assertEqual((s["bullets"], s["cell"]), (["GLM-9: new MI355X SGLang results (12-23)"],
                                                     "new MI355X SGLang results (12-23)"))

    def test_without_a_record_nothing_is_called_unchanged(self):
        s = self.since(None, [cline("mi355x", "sglang", [[100, 10]])])
        self.assertEqual((s["bullets"], s["cell"]), (["GLM-9: no earlier results to compare with"], "—"))


class TestCompareReport(unittest.TestCase):
    def report(self, lines, before, models=("GLM-9",)):
        return pc.compare_report(list(models), lines, before, date(2026, 12, 24), CLABELS)

    def test_the_interactivity_is_kept_once_chosen_from_mi355x_results(self):
        first = self.report({"GLM-9": clines(cline("b200", "vllm", [[50, 9], [200, 5]]))}, {})
        self.assertEqual((first["rows"], first["record"]["GLM-9"]["x"]), ([], 100))
        mine = clines(cline("mi355x", "vllm", [[50, 9], [200, 5]]))
        second = self.report({"GLM-9": mine}, first["record"])
        self.assertEqual(second["rows"][0]["x"], 200)  # not the 100 no MI355X result chose
        faster = clines(cline("mi355x", "vllm", [[50, 9], [120, 5]]))
        third = self.report({"GLM-9": faster}, second["record"])
        self.assertEqual(third["rows"][0]["x"], 200)

    def test_a_model_not_read_keeps_its_record_and_the_page_has_models_with_an_amd_line(self):
        old = pc.compare_record("Ergo", clines(cline("mi355x", "vllm", [[100, 9]])), VENDORS)
        rep = self.report({"GLM-9": clines(cline("mi300x", "vllm", [[100, 9]], day="2026-12-21")),
                           "GLM-8": clines(cline("b200", "vllm", [[100, 9]]))}, {"Ergo": old}, ("Ergo", "GLM-9", "GLM-8"))
        self.assertEqual(rep["record"]["Ergo"], old)
        self.assertEqual((rep["rows"], [m["name"] for m in rep["page"]["models"]]), ([], ["GLM-9"]))
        self.assertEqual(rep["data_date"], "2026-12-21")
        self.assertEqual(json.loads(json.dumps(rep["record"])), rep["record"])  # as state.json gives it back

    def test_the_last_reports_lines_reach_the_page_where_they_changed(self):
        before = self.report({"GLM-9": clines(cline("mi355x", "vllm", [[100, 9]]))}, {})["record"]
        rep = self.report({"GLM-9": clines(cline("mi355x", "vllm", [[100, 8]]))}, before)
        self.assertEqual(rep["page"]["models"][0]["previous"], [["mi355x", "vllm", "mtp", "fp4", "2026-12-20", [[100, 9]]]])


class TestSglangPosition(unittest.TestCase):
    """SGLang on an AMD chip against its other engines and the NVIDIA chips of its generation."""
    def rows(self, *lines, before=None, model="GLM-9"):
        return pc.sglang_position(model, clines(*lines), before, CLABELS)

    def test_the_ratio_is_over_the_range_both_were_measured_in(self):
        r = pc.range_ratio([cline("mi355x", "sglang", [[50, 100], [200, 100]])],
                           [cline("mi355x", "vllm", [[100, 50], [400, 50]]), cline("mi355x", "atom", [[10, 9], [60, 9]])])
        self.assertEqual((round(r["lo"]), round(r["hi"])), (50, 200))
        self.assertTrue(2 < r["ratio"] < 11.2)  # a stretch no engine was measured in does not count
        self.assertIsNone(pc.range_ratio([cline("a", "x", [[1, 1], [2, 1]])], [cline("a", "y", [[3, 1], [4, 1]])]))
        self.assertIsNone(pc.range_ratio([], [cline("a", "y", [[3, 1]])]))

    def test_the_nearest_result_same_precision_then_same_scale(self):
        mine = [cline("mi355x", "sglang", [[50, 9]])]
        node, fp8 = cline("b300", "sglang", [[50, 8]]), cline("b300", "sglang", [[50, 7]], "fp8")
        rack = {**cline("b300", "dynamo-sglang", [[50, 99]]), "deploy": ["disagg", "multi-node", "offload"]}
        self.assertEqual(pc.nearest(mine, [rack, fp8, node]), ([node], ""))
        self.assertEqual(pc.nearest(mine, [rack, fp8]), ([rack], "multi-node"))
        self.assertEqual(pc.nearest(mine, [fp8]), ([fp8], "FP8"))
        self.assertEqual(pc.nearest(mine, [])[0], [])

    def test_a_row_per_precision_and_what_moved_since_the_last_report(self):
        lines = (cline("mi355x", "sglang", [[50, 100], [200, 50]]), cline("mi355x", "sglang", [[50, 40], [200, 20]], "fp8"),
                 cline("mi355x", "atom", [[50, 200], [200, 100]]), cline("b300", "vllm", [[50, 80], [200, 40]]))
        fp4, fp8 = self.rows(*lines, before={"mi355x|fp4|other": 0.4, "mi355x|fp4|b300|vllm": 1.249})
        self.assertEqual((round(fp4["cells"]["other"]["ratio"], 2), fp4["cells"]["other"]["was"]), (0.5, 0.4))
        self.assertEqual((round(fp4["cells"]["b300|vllm"]["ratio"], 2), fp4["cells"]["b300|vllm"]["was"]), (1.25, None))
        self.assertNotIn("b300|sglang", fp4["cells"])
        self.assertNotIn("other", fp8["cells"])  # no other engine at FP8
        self.assertEqual(fp8["cells"]["b300|vllm"]["note"], "FP4")
        self.assertEqual(pc.position_record([fp4]), {"mi355x|fp4|other": 0.5, "mi355x|fp4|b300|vllm": 1.25})

    def test_mi455x_is_compared_with_vr200_once_it_has_results(self):
        (r,) = self.rows(cline("mi455x", "sglang", [[50, 100]]), cline("vr200", "vllm", [[50, 200]]), cline("b300", "vllm", [[50, 1]]))
        self.assertEqual((r["chip_name"], {k: c["ratio"] for k, c in r["cells"].items()}), ("MI455X", {"vr200|vllm": 0.5}))

    def test_the_summary_and_the_section(self):
        lines = {"A": clines(cline("mi355x", "sglang", [[50, 120]]), cline("mi355x", "atom", [[50, 100]])),
                 "Kimi-K3.1-Pro": clines(cline("mi355x", "sglang", [[50, 50]]), cline("mi355x", "atom", [[50, 100]]),
                                         cline("gb300", "sglang", [[50, 100]])),
                 "C": clines(cline("mi355x", "vllm", [[50, 1]]))}
        rep = pc.compare_report(["A", "Kimi-K3.1-Pro", "C", "D"], lines, {}, date(2026, 12, 24), CLABELS)
        self.assertEqual(rep["position_summary"], [
            "Against the other engines on MI355X: SGLang leads in 1 of 2 comparisons and trails in 1.",
            "Strongest: A (1.20x).", "Largest gaps: Kimi-K3.1-Pro (0.50x).", "No SGLang result on MI355X yet: C."])
        self.assertEqual(rep["record"]["A"]["sglang"], {"mi355x|fp4|other": 1.2})
        text = "\n".join(pr.render_position(rep))
        self.assertIn("| A FP4 | **1.20x** | — | — | — | — |", text)
        self.assertIn("| Kimi-K3.1-Pro FP4 † | **0.50x** | — | — | **0.50x** | — |", text)
        self.assertIn("InferenceX has no SGLang result on MI455X yet", text)
        self.assertIn("different speculative drafters", text)


class TestComparePage(unittest.TestCase):
    def page(self, title="GLM-9", front=((50, 9), (200, 5)), before=None):
        lines = clines(cline("mi355x", "sglang", front), cline("b200", "vllm", [[50, 8], [100, 7]]),
                       cline("b200", "vllm", [[80, 20], [100, 10]], "fp8"))
        return pc.page_data([pc.model_page_data(title, 100, lines, before, CLABELS)], CLABELS, date(2026, 12, 24))

    def test_the_envelope_is_the_best_line_measured_there(self):
        env = pc.envelope([cline("b200", "vllm", [[50, 8], [100, 4]]), cline("b200", "sglang", [[80, 20], [90, 10]])])
        at = {p[0]: p[1] for p in env}
        self.assertEqual({p[0]: p[2] for p in env if p[0] in (50, 80, 90, 100)}, {50: 0, 80: 1, 90: 1, 100: 0})  # whose it is
        self.assertEqual((at[50], at[80], at[90], at[100]), (8, 20, 10, 4))
        self.assertEqual([p[0] for p in env], sorted(at))
        gap = pc.envelope([cline("b200", "vllm", [[10, 8], [20, 4]]), cline("b200", "sglang", [[80, 20], [90, 10]])])
        self.assertEqual(gap.count(None), 1)  # nothing measured from 20 to 80
        self.assertEqual(pc.envelope([]), [])

    def test_an_envelope_for_every_choice_of_precisions(self):
        (m,) = self.page()["models"]
        self.assertEqual(sorted(m["envelopes"]["b200"]), ["fp4", "fp4,fp8", "fp8"])
        self.assertEqual(m["envelopes"]["b200"]["fp8"][0], [80, 20, 2])
        self.assertEqual(m["lines"][2][:4], ["b200", "vllm", "mtp", "fp8"])  # the line the point names

    def test_the_lower_bounds_of_the_table_are_on_the_page(self):
        lines = clines(cline("mi355x", "sglang", [[50, 9], [200, 5]]), cline("b200", "vllm", [[50, 8], [200, 4]]),
                       cline("b200", "sglang", [[150, 20]], "fp8"), cline("b300", "vllm", [[120, 7]]))
        m = pc.model_page_data("GLM-9", 100, lines, None, CLABELS)
        b200, b300 = ([x[:4] for x in m["lines"]].index([*k.split("|")]) for k in ("b200|sglang|mtp|fp8", "b300|vllm|mtp|fp4"))
        # B200's FP4 is measured at 100; the table takes the higher FP8, only measured from 150.
        self.assertEqual(m["bounds"], {"b200": {"fp8": [150, 20, b200], "fp4,fp8": [150, 20, b200]},
                                       "b300": {"fp4": [120, 7, b300]}})

    def test_the_last_reports_lines_are_drawn_where_they_changed_only(self):
        def before(front):
            return pc.compare_record("GLM-9", clines(cline("mi355x", "sglang", front)), VENDORS)["lines"]
        self.assertEqual(self.page(before=before([[50, 9], [200, 5]]))["models"][0]["previous"], [])
        self.assertEqual(self.page(before=before([[50, 7]]))["models"][0]["previous"],
                         [["mi355x", "sglang", "mtp", "fp4", "2026-12-20", [[50, 7]]]])

    def test_the_page_is_self_contained_and_its_data_cannot_close_the_script(self):
        html = pc.render_page(self.page(title="</script><img src=x>"))
        self.assertNotIn("/*DATA*/null", html)
        self.assertEqual(html.count("</script>"), 1)
        self.assertIn("\\u003c/script>", html)
        # "<!-- <script" would keep the element from closing: no "<" of the data is left.
        data = pc._script_json({"name": "a <!-- <script b"})
        self.assertNotIn("<", data)
        self.assertEqual(json.loads(data), {"name": "a <!-- <script b"})
        self.assertNotRegex(html, r"(?i)(?:src|href)\s*=\s*[\"']?(?:https?:)?//|@import|url\(|fetch\(")
        self.assertIn("dataset.ready = '1'", html)

    def test_a_screenshot_is_taken_again_only_when_what_it_draws_changes(self):
        def path(data, template="t"):
            (plan,) = pc.plan_shots(data, template)
            return plan["path"]
        a = path(self.page())
        self.assertRegex(a, r"^compare/[0-9a-f]{16}\.png$")
        self.assertEqual(path({**self.page(), "day": "2026-12-25"}), a)  # another day, the same chart
        self.assertNotEqual(path(self.page(front=((50, 9), (200, 6)))), a)
        self.assertNotEqual(path(self.page(), "t2"), a)
        with mock.patch("perf_compare.SHOT_VIEWPORT", {"width": 1, "height": 1}):
            self.assertNotEqual(path(self.page()), a)
        self.assertEqual(pc.plan_shots(self.page(title="GLM 9&x"), "t")[0]["state"], "m=GLM%209%26x&c=b300,gb300&e=sv&y=log&shot=1")


class TestCompareLines(unittest.TestCase):
    def test_every_chip_engine_and_deployment_on_one_pareto_line(self):
        rows = [row(1, x=10, y=100), row(2, x=20, y=50, disagg=True), row(3, x=15, y=40), row(4, x=30, y=20, multinode=True),
                row(5, hw="gb300", fw="tokenspeed"), row(6, scenario="8k/1k"), row(7, precision="fp8")]
        lines = pr.compare_lines(MUSE, rows)
        self.assertEqual(sorted(lines), ["gb300|tokenspeed|draft_model|fp4", "mi355x|sglang|draft_model|fp4",
                                         "mi355x|sglang|draft_model|fp8"])
        mine = lines["mi355x|sglang|draft_model|fp4"]
        self.assertEqual(mine["front"], [[10, 100], [20, 50], [30, 20]])
        self.assertEqual((mine["ids"], mine["deploy"]), (["1", "2", "3", "4"], ["disagg", "multi-node", "single-node"]))
        self.assertEqual(pr.compare_lines({**MUSE, "deprecatedScenarios": ["agentic-traces"]}, rows), {})
        (line,) = pr.compare_lines(MUSE, [{**row(1), "offload_mode": "on"}, {**row(2), "offload_mode": "off"}]).values()
        self.assertEqual(line["deploy"], ["offload", "single-node"])

    def test_the_headline_interactivity_else_the_p90_never_the_median(self):
        r = row(1, x=50, headline=False)
        self.assertIsNone(pr.compare_point(r))
        r["metrics"]["p90_intvty"] = 40
        self.assertEqual(pr.compare_point(r), (40, 1000))
        self.assertEqual(pr.compare_point(row(1, x=50)), (50, 1000))

    def test_a_line_is_its_newest_release(self):
        glm = {"name": "GLM-5.2", "dbKeys": ["glm5.2", "glm5.3"]}
        lines = pr.compare_lines(glm, [row(1, model="glm5.2", day="2026-12-01", y=999), row(2, model="glm5.3", day="2026-12-04")])
        self.assertEqual([x["ids"] for x in lines.values()], [["2"]])


def news(eid, day, vendors=(), engines=(), title="t"):
    return {"id": eid, "date": day, "vendors": list(vendors), "engines": list(engines), "tagLabel": "Results", "title": title,
            "anchor": f"https://inferencex.semianalysis.com/news#{eid}"}


class TestNews(unittest.TestCase):
    DAY = date(2026, 12, 24)

    def test_amd_or_sglang_of_the_last_seven_days_newest_first_amd_first(self):
        entries = [news("s", "2026-12-20", ["nvidia"], ["dynamo-sglang"]), news("n", "2026-12-20", ["nvidia"], ["vllm"]),
                   news("a", "2026-12-20", ["amd"], ["sglang"]), news("new", "2026-12-24", [], ["sglang"]),
                   news("edge", "2026-12-18", ["amd"]), news("old", "2026-12-17", ["amd"]), news("next", "2026-12-25", ["amd"])]
        self.assertEqual([e["id"] for e in pr.pick_news(entries, self.DAY)], ["new", "a", "s", "edge"])

    def test_at_most_ten(self):
        self.assertEqual(len(pr.pick_news([news(str(i), "2026-12-24", ["amd"]) for i in range(12)], self.DAY)), pr.NEWS_MAX)

    def test_a_malformed_entry_costs_no_other(self):
        good = news("g", "2026-12-24", ["amd"])
        odd = [{**good, "id": ["x"], "title": "listed"}, {**good, "id": "v", "vendors": 3, "engines": 4},
               {**good, "id": "e", "vendors": None, "engines": "sglang"}, {**good, "id": "d", "date": None},
               {**good, "id": None, "title": "one"}, {**good, "id": None, "title": "two"}, {**good, "id": None, "title": "two"}]
        self.assertEqual([e["title"] for e in pr.pick_news([*odd, good], self.DAY)], ["listed", "one", "two", "t"])

    def test_no_answer_is_none(self):
        with mock.patch("perf_report.infx_get", side_effect=pr.InferenceXError("down")):
            self.assertIsNone(pr.read_news())
        with mock.patch("perf_report.infx_get", return_value=[]):
            self.assertIsNone(pr.read_news())
        with mock.patch("perf_report.infx_get", return_value={"entries": [{"id": 1}, "x"]}):
            self.assertEqual(pr.read_news(), [{"id": 1}])


class TestCompareRun(unittest.TestCase):
    """The every-engine comparison in a whole report."""
    OLD = {"Muse-Spark-Open": [row(1, x=100, y=100), row(2, x=300, y=50), row(3, hw="b200", x=100, y=80),
                               row(4, hw="b200", x=300, y=40), row(5, hw="gb300", fw="tokenspeed", x=300, y=200, disagg=True)]}
    NOW = {"Muse-Spark-Open": [*OLD["Muse-Spark-Open"][1:], row(6, x=100, y=100),
                               row(7, fw="atom", x=100, y=300, disagg=True, day="2026-12-21"), row(8, fw="atom", x=300, y=150, day="2026-12-21")]}

    def go(self, store, day, rows=None, as_of=None, entries=(), taken=fake_compare_shots, **kw):
        fake = FakeInferenceX(self.NOW if rows is None else rows, as_of if as_of is not None else self.OLD, news=entries)
        with mock.patch("perf_report.infx_get", fake), mock.patch("perf_report.take_screenshots", side_effect=shots), \
                mock.patch("perf_report.take_compare_shots", side_effect=taken) as shot:
            return pr.run(store, day, publish=lambda body: 7, **kw), shot, fake

    def test_the_sections_come_after_the_impact_and_the_others_keep_their_headings(self):
        with tempfile.TemporaryDirectory() as d:
            out, _, _ = self.go(pr.LocalReportStore(d), date(2026, 12, 21), entries=[
                news("n1", "2026-12-21", ["amd"], title="SGLang [x] up"), news("n2", "2026-12-20", ["nvidia"], ["vllm"])])
            body = out["body"]
            heads = [h for h in body.splitlines() if h.startswith(("# ", "## "))]
            self.assertEqual(heads, [
                "# InferenceX Daily Report — 2026-12-21", "## SGLang on MI355X", "## Perf impact", "## Since last time (12-20)",
                "## MI355X vs. other chips", "## Every engine on AMD chips", "## InferenceX news (last 7 days, AMD or SGLang)",
                "## Changes since 2026-12-20", "## MI355X vs B200 / B300", "## Charts"])
            self.assertIn("- Muse-Spark-Open: new MI355X ATOM results (12-21)", body)
            # At 200 tok/s/user, log-log: ATOM 300 -> 150 over 100 -> 300; GB300 only measured at 300.
            self.assertIn("| Muse-Spark-Open | 200 tok/s/user | ATOM<br>194 tok/s/chip | 0.33x |", body)
            self.assertIn("| ≤0.97x |", body)
            self.assertIn("- 12-21 · Results · [SGLang \\[x\\] up](https://inferencex.semianalysis.com/news#n1)", body)
            self.assertNotIn("#n2", body)
            self.assertIn("### Muse-Spark-Open · compared at 200 tok/s/user\n\n![", body)
            self.assertIn("drawn by this bot from InferenceX's data, not by InferenceX", body)
            (page,) = Path(d, "compare").glob("*.html")
            self.assertIn(f"]({page.resolve().as_uri()})", body)
            self.assertEqual((out["compare_errors"], out["compare_tried"]), ({}, 1))

    def test_sglangs_position_is_in_the_teams_order_of_priority(self):
        both = {"Kimi-K3.1-Pro": [row(1, model="kimik3.1", x=100, y=100)], "Muse-Spark-Open": [row(2, x=100, y=100)]}
        with tempfile.TemporaryDirectory() as d:
            body = self.go(pr.LocalReportStore(d), date(2026, 12, 21), rows=both)[0]["body"]
        part = body.split("## SGLang on MI355X")[1].split("\n## ")[0]
        self.assertLess(part.index("| Muse-Spark-Open"), part.index("| Kimi-K3.1-Pro"))  # InferenceX lists Kimi first

    def test_the_next_day_compares_with_the_saved_record_and_takes_no_unchanged_chart(self):
        with tempfile.TemporaryDirectory() as d:
            store = pr.LocalReportStore(d)
            self.go(store, date(2026, 12, 21))
            self.assertEqual(store.get(pr.STATE_FILE)[0]["snapshots"][0]["compare"]["Muse-Spark-Open"]["x"], 200)
            self.go(store, date(2026, 12, 22))  # the previous result is gone from the chart
            out, shot, fake = self.go(store, date(2026, 12, 23))
            self.assertFalse(any(p and "date" in p for _, p in fake.calls))
            shot.assert_not_called()
            self.assertIn("Nothing new on MI355X since 2026-12-22.", out["body"])

    def test_a_model_inferencex_listed_since_is_new_and_one_it_did_not_answer_for_unknown(self):
        ergo = {"Ergo": [row(9, fw="vllm", model="ergo", x=150)]}
        for unread, text in (([], "- Ergo: new MI355X vLLM results (12-18)"),
                             (["Ergo"], "- Ergo: no earlier results to compare with")):
            with tempfile.TemporaryDirectory() as d:
                store = pr.LocalReportStore(d)
                self.go(store, date(2026, 12, 21))
                state, version = store.get(pr.STATE_FILE)
                self.assertNotIn("Ergo", {k for k, x in state["snapshots"][-1]["compare"].items() if x["lines"]})
                del state["snapshots"][-1]["compare"]["Ergo"]  # not in /views/options that day
                state["snapshots"][-1]["unread"] = unread
                store.put(pr.STATE_FILE, state, version, "seed")
                out, _, _ = self.go(store, date(2026, 12, 22), {**self.NOW, **ergo})
                self.assertIn(text, out["body"])

    def test_the_first_report_knows_which_models_its_baseline_lacks(self):
        with mock.patch("perf_report.infx_get", FakeInferenceX({}, self.OLD, fail={"Ergo"})):
            base = pr.inferencex_as_of([MUSE, OPTIONS["models"][0]], date(2026, 12, 20), {})
        self.assertEqual((sorted(base["compare"]), base["unread"]), (["Muse-Spark-Open"], ["Ergo"]))
        self.assertEqual(sorted(pr.compare_baseline([MUSE, OPTIONS["models"][0]], base, {})), ["Muse-Spark-Open"])

    def test_models_keep_inferencexs_order_the_warning_and_amds_other_chips_apart(self):
        rows = {**self.NOW, "Ergo": [row(9, fw="vllm", model="ergo", x=150), row(10, hw="mi300x", model="ergo", x=150),
                                     row(11, hw="x1", model="ergo", x=150, y=500)],
                "Kimi-K3.1-Pro": [row(12, model="kimik3.1")]}
        ergo, kimi, *rest = OPTIONS["models"]
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(OPTIONS, models=[kimi, ergo, *rest]):
            body = self.go(pr.LocalReportStore(d), date(2026, 12, 21), rows)[0]["body"]
            page = next(Path(d, "compare").glob("*.html")).read_text(encoding="utf-8")
        table = [x for x in body.split("## MI355X vs. other chips")[1].split("**How to read it")[0].splitlines() if x.startswith("| ")]
        # Neither the tracked order (Muse first) nor the alphabet's; Ergo has no SGLang result.
        self.assertEqual([x.split(" | ")[0] for x in table[1:]], ["| Kimi-K3.1-Pro", "| Ergo ⚠", "| Muse-Spark-Open"])
        # MI300X is no other vendor's chip; a label is plain words, so it mentions no one.
        self.assertIn(" | X1 @\u200boctocat 2.00x | ", table[2])
        self.assertIn("- Ergo: new MI300X SGLang results (12-18)", body)
        self.assertNotIn("@octocat", body)
        self.assertIn('"mi300x":["MI300X","AMD"]', page)

    def test_a_revised_result_is_not_called_nothing_new(self):
        rows = [{**r, "metrics": {**r["metrics"], "tput_per_gpu": r["metrics"]["tput_per_gpu"] * (0.8 if r["framework"] == "atom" else 1)}}
                for r in self.NOW["Muse-Spark-Open"]]
        with tempfile.TemporaryDirectory() as d:
            store = pr.LocalReportStore(d)
            self.go(store, date(2026, 12, 21))
            body = self.go(store, date(2026, 12, 22), {"Muse-Spark-Open": rows})[0]["body"]
        self.assertIn("No new results on MI355X since 2026-12-21, but published ones changed", body)
        self.assertNotIn("Nothing new on MI355X", body)
        self.assertIn("| MI355X ATOM -20% |", body)

    def test_a_snapshot_from_before_the_comparison_is_rebuilt_from_inferencex(self):
        with tempfile.TemporaryDirectory() as d:
            store = pr.LocalReportStore(d)
            store.put(pr.STATE_FILE, pr.with_snapshot({}, {"date": "2026-12-20", "curves": pr.build_curves(
                MUSE, self.OLD["Muse-Spark-Open"])}), None, "seed")
            out, _, fake = self.go(store, date(2026, 12, 21))
            self.assertIn(("benchmarks", {"model": "Muse-Spark-Open", "date": "2026-12-20"}), fake.calls)
            self.assertIn("new MI355X ATOM results", out["body"])
            self.assertEqual([s["date"] for s in store.get(pr.STATE_FILE)[0]["snapshots"]], ["2026-12-20", "2026-12-21"])

    def test_a_failed_shot_and_no_news_are_said_and_the_report_goes_out(self):
        with tempfile.TemporaryDirectory() as d:
            def failed(page, plans):
                raise RuntimeError("no chromium")
            out, _, _ = self.go(pr.LocalReportStore(d), date(2026, 12, 21), entries=None, taken=failed)
            self.assertIn("No screenshot: RuntimeError: no chromium.", out["body"])
            self.assertIn("InferenceX did not answer for its news.", out["body"])
            self.assertEqual((len(out["compare_errors"]), out["compare_tried"], out["errors"]), (1, 1, {}))

    def test_a_past_day_or_a_run_that_keeps_nothing_takes_no_comparison_screenshot(self):
        with tempfile.TemporaryDirectory() as d:
            out, shot, _ = self.go(pr.LocalReportStore(d), date(2026, 12, 21), write=False)
            shot.assert_not_called()  # a dry run without --out keeps nothing
            self.assertIn("The interactive chart is not kept", out["body"])
            self.assertFalse(any(Path(d).iterdir()))
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as o:
            fake = FakeInferenceX({}, self.OLD)
            with mock.patch("perf_report.infx_get", fake), mock.patch("perf_report.take_compare_shots") as shot:
                out = pr.run(pr.LocalReportStore(d), date(2026, 12, 21), write=False, out_dir=Path(o), as_of=True)
            shot.assert_not_called()
            self.assertIn("no screenshot is taken for a report of a past day (2026-12-21)", out["body"])
            self.assertTrue(Path(o, "compare.html").exists())
            self.assertFalse(any(Path(d).iterdir()))

    def test_a_model_inferencex_did_not_answer_for_is_named(self):
        with tempfile.TemporaryDirectory() as d:
            store = pr.LocalReportStore(d)
            self.go(store, date(2026, 12, 21))
            kept = store.get(pr.STATE_FILE)[0]["snapshots"][-1]["compare"]["Muse-Spark-Open"]
            fake = FakeInferenceX({"Ergo": [row(9, fw="vllm", model="ergo")]}, fail={"Muse-Spark-Open"})
            with mock.patch("perf_report.infx_get", fake), mock.patch("perf_report.take_screenshots", side_effect=shots):
                out = pr.run(store, date(2026, 12, 22))
            self.assertIn("Not in this comparison, as InferenceX did not answer for them: Muse-Spark-Open.", out["body"])
            self.assertEqual(store.get(pr.STATE_FILE)[0]["snapshots"][-1]["compare"]["Muse-Spark-Open"], kept)

    def test_the_analysis_agents_report_is_without_the_comparison(self):
        with tempfile.TemporaryDirectory() as d, mock.patch("perf_report.infx_get", FakeInferenceX(self.NOW, self.OLD)), \
                mock.patch("perf_report.run_analysis_agent", return_value=None) as agent:
            pr.analyze(pr.LocalReportStore(d), date(2026, 12, 21))
        given = json.dumps(agent.call_args.args[0], ensure_ascii=False)
        self.assertIn("## Changes since 2026-12-20", given)
        self.assertNotIn("other chips", given)


class TestCell(unittest.TestCase):
    def test_a_cell_is_plain_words_on_its_lines(self):
        self.assertEqual(pr._cell("a|b <b>\n~1.01x"), "a\\|b &lt;b&gt;<br>\\~1.01x")


class TestCompareShots(unittest.TestCase):
    PLANS = [{"path": f"compare/{i}.png", "state": f"m={i}&shot=1", "model": str(i), "x": 100} for i in (1, 2, 3)]

    def test_a_script_error_or_a_page_that_does_not_draw_costs_only_its_chart(self):
        good, broken = mock.Mock(), mock.Mock()
        good.locator.return_value.screenshot.return_value = b"PNG"
        broken.on.side_effect = lambda event, f: f("TypeError: x is undefined\n at y")
        ctx = mock.Mock()
        ctx.new_page.side_effect = [good, broken, RuntimeError("renderer crashed")]
        pw = mock.MagicMock()
        pw.__enter__.return_value.chromium.launch.return_value.new_context.return_value = ctx
        api = mock.Mock(sync_playwright=lambda: pw)
        with mock.patch.dict(sys.modules, {"playwright": mock.Mock(sync_api=api), "playwright.sync_api": api}), \
                mock.patch("perf_report.compress_png", side_effect=lambda b: b):
            out = REAL_COMPARE_SHOTS(Path("page.html"), self.PLANS)
        self.assertEqual(out, {"compare/1.png": {"png": b"PNG"},
                               "compare/2.png": {"error": "the page's script failed: TypeError: x is undefined"},
                               "compare/3.png": {"error": "RuntimeError: renderer crashed"}})
        self.assertTrue(good.goto.call_args.args[0].endswith("/page.html#m=1&shot=1"))
        ctx.route.assert_called_once_with("**/*", pr._local_only)

    def test_no_request_leaves_the_page(self):
        for url, asked in (("https://x/y", "abort"), ("HTTP://x", "abort"), ("file:///c.html", "continue_")):
            route = mock.Mock()
            route.request.url = url
            pr._local_only(route)
            self.assertEqual([c[0] for c in route.method_calls], [asked])


class TestBlobUrl(unittest.TestCase):
    def test_a_page_is_linked_where_it_opens(self):
        self.assertEqual(pr.GitHubReportStore("t", "b/r").blob_url("compare/a.html"),
                         "https://github.com/b/r/blob/perf-report/compare/a.html")
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(pr.LocalReportStore(d).blob_url("compare/a.html"),
                             Path(d, "compare", "a.html").resolve().as_uri())


class TestOldTitle(unittest.TestCase):
    def test_a_rerun_finds_the_days_issue_under_its_old_title(self):
        found = mock.Mock(status_code=200, json=lambda: [
            {"number": 5, "title": "[Perf Report] InferenceX MI355X vs B200/B300 - 2026-12-22"}])
        found.raise_for_status = mock.Mock()
        with mock.patch("perf_report.gh_get", return_value=found):
            self.assertEqual(pr.find_report_issue("t", "b/r", date(2026, 12, 22)), 5)


if __name__ == "__main__":
    unittest.main()
