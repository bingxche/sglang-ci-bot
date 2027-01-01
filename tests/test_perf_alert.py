import io
import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

import perf_alert as pa  # noqa: E402
import perf_compare as pc  # noqa: E402
import perf_report as pr  # noqa: E402
from test_perf_report import CLABELS, KIMI, LABELS, MUSE, cline, clines, curve  # noqa: E402

DAY = date(2026, 12, 24)
REPO = "o/bot"
HOOK = "https://hooks.example/secret-path"
RAW = f"https://raw.githubusercontent.com/{REPO}/perf-report"
ISSUE = f"https://github.com/{REPO}/issues/7"


def body_of(old: list[dict], new: list[dict], analysis=None, unread=(), compare=None) -> str:
    """A report as render_report() writes it, so a change of its layout fails here."""
    before = {"|".join((c["model"], c["framework"], c["spec"], c["precision"], c["gpu"])): c for c in old}
    after = {"|".join((c["model"], c["framework"], c["spec"], c["precision"], c["gpu"])): c for c in new}
    models = [MUSE, KIMI]
    found = pr.changes(before, after, {m["name"] for m in models})
    data = {"models": models, "labels": LABELS, "curves": after, "unread": list(unread), "changelog": {}}
    charts = pr.plan_charts(models, after)
    urls = {c["path"]: f"{RAW}/images/{i:016x}.png" for i, c in enumerate(charts)}
    vs, vs_before = pr.versus(after), pr.versus(before)
    if callable(analysis):
        analysis = analysis(pr.events(found, vs, vs_before, pr._order(models)))
    return pr.render_report(DAY, data, {"date": "2026-12-23", "source": "report"}, found, vs, vs_before, charts, {}, urls,
                            analysis=analysis, compare=compare)


def compared() -> dict:
    """compare_part()'s result: SGLang trails on Kimi and leads on Muse."""
    lines = {"Muse-Spark-Open": clines(cline("mi355x", "sglang", [[50, 120]]), cline("mi355x", "atom", [[50, 100]]),
                                       cline("b300", "sglang", [[50, 100]], "fp8")),
             "Kimi-K3.1-Pro": clines(cline("mi355x", "sglang", [[50, 50]]), cline("mi355x", "atom", [[50, 100]]),
                                     cline("gb300", "vllm", [[50, 100]]))}
    before = {"Kimi-K3.1-Pro": {"x": 100, "lines": {}, "rivals": {}, "sglang": {"mi355x|fp4|other": 0.8}}}
    rep = pc.compare_report(list(lines), lines, before, DAY, CLABELS)
    shots = [{"model": m, "x": 100, "url": f"{RAW}/compare/{i:016x}.png"} for i, m in enumerate(lines)]
    return {"report": rep, "page_url": None, "shots": shots, "news": []}


def pts(k: float) -> list[tuple]:
    return [(50.0, 1000 * k), (100.0, 600 * k), (200.0, 200 * k)]


OLD = [curve("mi355x", pts(1.0)), curve("b200", pts(0.8)), curve("b300", pts(2.0)),
       curve("mi355x", pts(1.0), model="Kimi-K3.1-Pro", fw="vllm", spec="mtp")]
NEW = [curve("mi355x", pts(0.7)), curve("b200", pts(0.8)), curve("b300", pts(2.0)),
       curve("mi355x", pts(1.01), model="Kimi-K3.1-Pro", fw="vllm", spec="mtp")]


def notes(evs: list[dict]) -> dict:
    e = evs[0]
    note = {"fp": e["fp"], "why": {"confidence": "HIGH", "text": "a new image", "disconfirming": "none"},
            "prs": [{"repo": "sgl-project/sglang", "number": 12, "title": "Fix [x]", "state": "merged", "role": "cause",
                     "confidence": "HIGH", "note": ""}],
            "todo": "Bisect request\\_latency. Then rerun.", "evidence": []}
    return {"summary": "MI355X fell in [sgl-project/sglang\\#\u200b12](https://github.com/sgl-project/sglang/pull/12).",
            "notes": {e["event"]: note}, "asked": [x["event"] for x in evs], "skipped": [], "dropped": []}


class TestParse(unittest.TestCase):
    def test_reads_back_what_the_report_says(self):
        r = pa.parse_report(body_of(OLD, NEW, notes))
        self.assertEqual(r["since"], "2026-12-23")
        self.assertEqual(r["today"], "MI355X fell in sgl-project/sglang#12.")
        self.assertEqual([e["priority"] for e in r["events"]], ["high", "low"])
        high = r["events"][0]
        self.assertEqual(high["curve"], "Muse-Spark-Open · Agentic FP4 · MI355X SGLang (draft model)")
        self.assertIn("▼ -30.0% at equal interactivity", high["change"])
        self.assertIn("MI355X", high["reason"])
        self.assertEqual(high["prs"], [("sglang#12", "https://github.com/sgl-project/sglang/pull/12")])
        self.assertEqual(high["todo"], "Bisect request_latency. Then rerun.")
        muse = r["rows"][0]
        self.assertEqual((muse["model"], muse["framework"]), ("Muse-Spark-Open", "SGLang (draft model)"))
        self.assertEqual([x["ratio"] for x in muse["ratios"]], [0.88, 0.35])
        self.assertEqual(muse["ratios"][0]["was"], "1.25×")

    def test_charts_of_the_changed_curves_most_important_first(self):
        r = pa.parse_report(body_of(OLD, NEW))
        self.assertEqual([c["title"] for c in pa.pick_charts(r)],
                         ["Muse-Spark-Open · Agentic · FP4 · SGLang", "Kimi-K3.1-Pro · Agentic · FP4 · vLLM"])
        self.assertTrue(r["charts"][0]["image"].startswith(f"{RAW}/images/"))

    def test_quiet_day(self):
        r = pa.parse_report(body_of(OLD, OLD))
        self.assertEqual((r["events"], r["today"]), ([], ""))
        self.assertEqual(len(pa.pick_charts(r)), 1)

    def test_agent_failure_and_unread_models(self):
        r = pa.parse_report(body_of(OLD, NEW, {"error": "timeout"}, unread=["Kimi-K3.1-Pro"]))
        self.assertTrue(r["agent_failed"])
        self.assertEqual(r["unread"], "Kimi-K3.1-Pro")

    def test_an_unfinished_or_changed_report_is_an_error(self):
        body = body_of(OLD, NEW)
        for bad in ("The report follows.", body.replace("- **Muse", "* **Muse"), body.replace("## MI355X vs", "## MI vs"),
                    body.replace("## Perf impact", "## Impact")):
            with self.assertRaises(pa.AlertError):
                pa.parse_report(bad)

    def test_plain_revives_no_markup(self):
        self.assertEqual(pa.plain("\\[a\\](https:\u200b//evil.example) \\*b\\* `c` &lt;at&gt;"),
                         "[a] (evil.example) ∗b∗ c ‹at›")

    def test_shorten_keeps_sentences(self):
        self.assertEqual(pa.shorten("One is here. Two is longer than that.", 20), "One is here. …")
        self.assertEqual(pa.shorten("short", 20), "short")


class TestPosition(unittest.TestCase):
    def test_read_back(self):
        p = pa.parse_report(body_of(OLD, NEW, compare=compared()))["position"]
        self.assertEqual(p["summary"][0], "Against the other engines on MI355X: SGLang leads in 1 of 2 comparisons and trails in 1.")
        (table,) = p["tables"]
        self.assertEqual(table["heads"][:3], ["MI355X SGLang", "vs. other engines on MI355X", "vs. B300 SGLang"])
        muse, kimi = table["rows"]
        self.assertEqual((muse["name"], muse["ratios"][1]), ("Muse-Spark-Open FP4", {"ratio": 1.2, "text": "1.20x", "more": "FP8"}))
        self.assertEqual((kimi["name"], kimi["ratios"][0]["more"]), ("Kimi-K3.1-Pro FP4 †", "was 0.80x"))
        self.assertIsNone(pa.parse_report(body_of(OLD, NEW))["position"])

    def test_a_changed_layout_is_an_error(self):
        body = body_of(OLD, NEW, compare=compared())
        for bad in (body.replace("**1.20x**", "1.20x"), body.replace("- Against", "* Against").replace("- Str", "* Str")
                    .replace("- Largest", "* Largest")):
            with self.assertRaises(pa.AlertError):
                pa.parse_report(bad)

    def test_charts_of_the_changed_models_then_of_the_largest_gaps(self):
        quiet = pa.pick_charts(pa.parse_report(body_of(OLD, OLD, compare=compared())))
        self.assertEqual([c["model"] for c in quiet], ["Kimi-K3.1-Pro", "Muse-Spark-Open"])
        moved = pa.pick_charts(pa.parse_report(body_of(OLD, NEW, compare=compared())))
        self.assertEqual([c["model"] for c in moved], ["Muse-Spark-Open", "Kimi-K3.1-Pro"])
        self.assertTrue(moved[0]["image"].startswith(f"{RAW}/compare/"))

    def test_the_card_leads_with_it(self):
        card = pa.build_card(DAY, pa.parse_report(body_of(OLD, NEW, compare=compared())), ISSUE, [])
        text = json.dumps(card, ensure_ascii=False)
        self.assertIn("SGLang on MI355X vs B300 / GB300", card["body"][0]["text"])
        self.assertLess(text.index("SGLang leads in 1 of 2"), text.index("High priority"))
        cells = [c["items"][0] for b in card["body"] if b["type"] == "ColumnSet" for c in b["columns"]]
        self.assertEqual([c["color"] for c in cells if "color" in c], ["Good", "Good", "Attention", "Attention"])


class TestCard(unittest.TestCase):
    def card(self, body, images=()):
        return pa.build_card(DAY, pa.parse_report(body), ISSUE, list(images))

    def test_card(self):
        r = pa.parse_report(body_of(OLD, NEW, notes))
        card = pa.build_card(DAY, r, ISSUE, pa.pick_charts(r))
        text = json.dumps(card, ensure_ascii=False)
        self.assertIn("2 curves changed since 2026-12-23: 1 high priority · 1 low priority", text)
        self.assertIn("[sglang#12](https://github.com/sgl-project/sglang/pull/12)", text)
        cells = [c["items"][0] for b in card["body"] if b["type"] == "ColumnSet" for c in b["columns"]]
        self.assertEqual([c["color"] for c in cells if "color" in c], ["Attention", "Attention"])
        self.assertEqual(sum(b["type"] == "Image" for b in card["body"]), 2)
        self.assertEqual(card["actions"][0]["url"], ISSUE)
        self.assertNotIn("<at>", text)
        self.assertNotIn("entities", text)

    def test_quiet_day_card(self):
        self.assertIn("No tracked curve changed since 2026-12-23", json.dumps(self.card(body_of(OLD, OLD))))

    def test_a_long_report_shrinks_and_says_so(self):
        r = pa.parse_report(body_of(OLD, NEW, notes))
        r["events"] = [dict(r["events"][0]) for _ in range(60)] + [dict(r["events"][1]) for _ in range(60)]
        r["rows"] = r["rows"] * 40
        card = pa.build_card(DAY, r, ISSUE, [])
        self.assertLessEqual(pa.card_bytes(card), pa.CARD_MAX_BYTES)
        self.assertRegex(json.dumps(card), r"\d+ more in the \[full report\]")

    def test_a_card_that_cannot_fit_is_an_error(self):
        r = pa.parse_report(body_of(OLD, NEW))
        r["unread"] = "x" * pa.CARD_MAX_BYTES
        with self.assertRaises(pa.AlertError):
            pa.build_card(DAY, r, ISSUE, [])


def reply(status=200, data=None, content=b""):
    r = requests.Response()
    r.status_code = status
    r._content = content if data is None else json.dumps(data).encode()
    return r


class TestSend(unittest.TestCase):
    def send(self, *answers):
        with mock.patch.object(pa.requests, "post", side_effect=answers) as post, mock.patch.object(pa.time, "sleep"):
            try:
                return pa.send(HOOK, {"body": []}), post.call_count
            except pa.AlertError as e:
                self.assertNotIn("secret-path", str(e))
                return str(e), post.call_count

    def test_sent(self):
        self.assertEqual(self.send(reply(202)), (None, 1))

    def test_tried_again_when_teams_did_not_take_it(self):
        self.assertEqual(self.send(requests.ConnectTimeout(HOOK), reply(429), reply(202)), (None, 3))

    def test_not_tried_again_when_it_may_have_gone_out_or_was_refused(self):
        why, calls = self.send(requests.ReadTimeout(HOOK))
        self.assertEqual(calls, 1)
        self.assertIn("may have gone out", why)
        self.assertEqual(self.send(reply(400))[1], 1)


class TestRun(unittest.TestCase):
    def go(self, mode="post", webhook=HOOK, comments=(), body=None, issue=7, served=True, out=None, post_comment=None):
        png = io.BytesIO()
        try:
            from PIL import Image
            Image.new("RGB", (1336, 730), "white").save(png, "PNG")
        except ImportError:
            pass

        def get(url, headers=None, **kw):
            if url.endswith("/comments"):
                return reply(data=list(comments))
            if url.endswith("/issues/7"):
                return reply(data={"body": body_of(OLD, NEW) if body is None else body})
            return reply(content=png.getvalue())
        with mock.patch.object(pa, "find_report_issue", return_value=issue), mock.patch.object(pa, "gh_get", side_effect=get), \
                mock.patch.object(pa.GitHubReportStore, "has", return_value=False), \
                mock.patch.object(pa.GitHubReportStore, "put_bytes") as self.put, mock.patch.object(pa, "_served", return_value=served), \
                mock.patch.object(pa, "send") as self.sent, \
                mock.patch.object(pa, "post_comment", side_effect=post_comment) as self.comment:
            return pa.run("t", REPO, DAY, mode, webhook, out)

    def test_sends_once_and_marks_the_issue(self):
        self.assertIn("sent the card of issue 7", self.go())
        self.sent.assert_called_once()
        self.assertIn(pa.MARKER.format(day=DAY), self.comment.call_args.args[3])

    def test_a_day_already_sent_is_not_sent_again(self):
        mark = pa.MARKER.format(day=DAY)
        self.assertIn("already", self.go(comments=[{"body": mark, "user": {"login": "github-actions[bot]"}}]))
        self.sent.assert_not_called()
        self.go(comments=[{"body": mark, "user": {"login": "someone"}, "author_association": "NONE"}])
        self.sent.assert_called_once()  # not anyone's word

    def test_dry_run_writes_only_the_files(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIn("was not sent", self.go(mode="dry-run", webhook="", out=Path(d)))
            card = json.loads((Path(d) / "teams-card.json").read_text(encoding="utf-8"))
        self.assertEqual(card["type"], "AdaptiveCard")
        for call in (self.sent, self.comment, self.put):
            call.assert_not_called()

    def test_pictures_makes_the_copies_and_sends_nothing(self):
        try:
            import PIL  # noqa: F401
        except ImportError:
            self.skipTest("Pillow is not installed")
        self.assertIn("was not sent", self.go(mode="pictures", webhook="", body=body_of(OLD, NEW, compare=compared())))
        self.assertEqual([c.args[0] for c in self.put.call_args_list], [f"teams/{i:016x}.png" for i in (0, 1)])
        self.sent.assert_not_called()
        self.comment.assert_not_called()

    def test_errors(self):
        for kw in ({"webhook": ""}, {"issue": None}, {"body": "The report follows."}):
            with self.assertRaises(pa.AlertError):
                self.go(**kw)
        with self.assertRaisesRegex(pa.AlertError, "send it twice"):
            self.go(post_comment=requests.ConnectionError("x"))

    def test_goes_out_without_a_picture_that_is_not_served(self):
        self.assertIn("0 charts", self.go(served=False))
        self.sent.assert_called_once()

    def test_the_copy_fits_teams(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow is not installed")
        self.go()
        path, data = self.put.call_args_list[0].args[:2]
        self.assertRegex(path, r"^teams/[0-9a-f]+\.png$")
        self.assertLessEqual(max(Image.open(io.BytesIO(data)).size), 1024)

    def test_only_this_repos_screenshots(self):
        chart = {"title": "t", "image": "https://elsewhere.example/a.png", "url": "u"}
        self.assertIsNone(pa.teams_image(chart, pa.GitHubReportStore("t", REPO), None, write=True))


class TestMain(unittest.TestCase):
    def main(self, mode, *argv):
        env = {"PERF_REPORT_TEAMS": mode, "PERF_REPORT_TOKEN": "t", "TEAMS_WEBHOOK_URL": HOOK}
        with mock.patch.dict(pa.os.environ, env), mock.patch.object(sys, "argv", ["perf_alert.py", *argv]), \
                mock.patch.object(pa, "run", return_value="done") as run:
            return pa.main(), run

    def test_modes(self):
        for mode, argv, code, used in (("", (), 0, "dry-run"), ("post", (), 0, "post"), ("post", ("--dry-run",), 0, "dry-run"),
                                       ("pictures", (), 0, "pictures"),
                                       ("off", (), 0, None), ("on", (), 1, None)):
            with self.subTest(mode=mode, argv=argv):
                got, run = self.main(mode, *argv)
                self.assertEqual(got, code)
                self.assertEqual(run.call_args.args[3] if run.called else None, used)


if __name__ == "__main__":
    unittest.main()
