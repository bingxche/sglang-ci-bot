"""The CI Autofix Shadow Review: staged evidence, the recorded verdict, and that it never blocks."""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import autofix  # noqa: E402
import autofix_shadow as shadow  # noqa: E402
import autofix_state as af_state  # noqa: E402
import utils  # noqa: E402

NOW = datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)
TEST = "test/registered/attention/unittests/gdn/test_aiter.py"
HOOK = "python/sglang/srt/arg_groups/attention_hook.py"
LOG = (f'  File "/sglang-checkout/{TEST}", line 40, in test_replayssm_spec_rejects_aiter_verify\n'
       f'  File "/opt/venv/lib/python3.12/site-packages/sglang/srt/arg_groups/attention_hook.py", line 506\n'
       "OSError: dummy is not a local folder\n")
DIFF = (f"diff --git a/{TEST} b/{TEST}\n--- a/{TEST}\n+++ b/{TEST}\n@@ -38,3 +38,4 @@\n"
        "+    with mock.patch.object(attention_hook, 'model_config_of'):\n")
FIX = {"root_cause": "THE FIXER'S ROOT CAUSE", "confidence": "HIGH", "fix_kind": "root-cause",
       "pr": {"title": "Give the test a model config", "motivation": "THE FIXER'S MOTIVATION"}}
CLAUDE = {"verdict": "PASS", "checks": {"root_cause": "CLAUDE'S CHECK"}, "reasons": []}


def block(name: str, data: dict) -> str:
    return f"Reasoning.\n\n```json {name}\n{json.dumps(data)}\n```\n"


ANSWERS = [
    block("autofix-shadow-expect", {"defect_location": f"{HOOK}:handle_linear_attn_backend — check order"}),
    block("autofix-shadow-patch", {"verdict": "FAIL", "objections": [
        {"claim": "stubs around the product's new call order", "evidence": f"{HOOK}:506"}]}),
    block("autofix-shadow-review", {"verdict": "FAIL", "changed": False, "objections": [
        {"claim": "stubs around the product's new call order", "evidence": f"{HOOK}:506"}],
        "agrees_with_reviewer": False, "disagreement": "the aiter check belongs above the Mamba2 check"}),
]


class StagedReviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.wt = Path(self.tmp.name)
        for rel, text in ((TEST, "def test_replayssm_spec_rejects_aiter_verify():\n    pass\n"),
                          (HOOK, "def handle_linear_attn_backend():\n    _is_mamba2_ssd_model()\n")):
            (self.wt / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.wt / rel).write_text(text)
        self.plan = {"id": "R671", "name": "gdn test_aiter", "tests": [[TEST, "test_replayssm_spec_rejects_aiter_verify"]]}
        self.context = {"problem.md": "# Problem: gdn test_aiter\n", "logs/1.txt": LOG,
                        "previous-attempt.md": "THE PREVIOUS FIXER'S ROOT CAUSE"}
        self.sent = []

    def tearDown(self):
        self.tmp.cleanup()

    def fake_ask(self, answers):
        def ask(messages, timeout=0):
            self.sent.append([dict(m) for m in messages])
            answer = answers[len(self.sent) - 1]
            if isinstance(answer, Exception):
                raise answer
            return answer, {"total_cost": 1.5}
        return ask

    def review(self, answers, seen=True):
        with mock.patch.object(shadow, "ask", self.fake_ask(answers)), \
                mock.patch.object(shadow, "git", mock.Mock(return_value="old line\n" * 50)):
            r = shadow.ShadowReview(self.plan, self.wt, "abc123", self.context)
            if seen:
                r.saw(DIFF, FIX, "[Test] [AMD] gdn: Give the test a model config", CLAUDE)
            return r.finish()

    def test_each_stage_sees_only_what_it_should(self):
        result = self.review(ANSWERS)
        first, second, third = (s[-1]["content"] for s in self.sent)
        # Stage 1: the evidence and the source the logs name, never the fix or a fixer's story.
        self.assertIn("OSError: dummy", first)
        self.assertIn(f"===== {TEST}", first)
        self.assertIn(f"===== {HOOK}", first)  # a site-packages frame, mapped to the checkout
        for later in ("model_config_of", "THE FIXER", "THE PREVIOUS FIXER", "CLAUDE'S CHECK"):
            self.assertNotIn(later, first)
        # Stage 2: the patch, still without the fixer's account or the other review.
        self.assertIn("mock.patch.object(attention_hook", second)
        self.assertNotIn("THE FIXER", second)
        self.assertNotIn("CLAUDE'S CHECK", second)
        # Stage 3: the account and the other verdict, in the same conversation.
        self.assertIn("THE FIXER'S ROOT CAUSE", third)
        self.assertIn("CLAUDE'S CHECK", third)
        self.assertEqual([m["role"] for m in self.sent[2]], ["user", "assistant"] * 2 + ["user"])
        self.assertEqual((result["verdict"], result["patch_verdict"], result["claude"], result["agrees"]),
                         ("FAIL", "FAIL", "PASS", False))
        self.assertIn(f"{HOOK}:506", result["objections"][0])
        self.assertEqual((result["cost"], result["model"]), (4.5, "gpt-6.3-astra"))

    def test_an_error_is_recorded_and_never_raised(self):
        result = self.review([ANSWERS[0], TimeoutError("no answer in 1200 s")])
        self.assertIn("no answer in 1200 s", result["error"])
        self.assertEqual(result["claude"], "PASS")
        self.sent = []
        result = self.review(["no block here"])
        self.assertIn("autofix-shadow-expect", result["error"])
        # A block of an unexpected shape is a missing verdict, not a crashed attempt.
        self.sent = []
        odd = block("autofix-shadow-review", {"verdict": "FAIL", "objections": {"claim": "one"}, "agrees_with_reviewer": 1})
        result = self.review([ANSWERS[0], ANSWERS[1], odd])
        self.assertEqual(result["objections"], ["one — "])
        with mock.patch.object(shadow, "compact", side_effect=TypeError("bad")):
            self.sent = []
            self.assertIn("verdict: TypeError", self.review(ANSWERS)["error"])

    def test_a_verdict_must_be_pass_or_fail(self):
        final = block("autofix-shadow-review", {"objections": []})
        self.assertIn("no PASS/FAIL verdict", self.review([ANSWERS[0], ANSWERS[1], final])["error"])

    def test_no_patch_reviewed_means_no_verdict(self):
        self.assertEqual(self.review(ANSWERS, seen=False), {})
        # A stage-1 failure is still recorded: a missing key must not go unnoticed.
        with mock.patch.object(shadow, "render", side_effect=RuntimeError("no template")):
            self.assertIn("no template", self.review(ANSWERS, seen=False)["error"])

    def test_objections_withdrawn_in_stage_3_are_not_recorded(self):
        final = block("autofix-shadow-review", {"verdict": "PASS", "changed": True, "objections": [],
                                                "agrees_with_reviewer": True})
        self.assertEqual(self.review([ANSWERS[0], ANSWERS[1], final])["objections"], [])

    def test_the_full_exchange_is_archived(self):
        with tempfile.TemporaryDirectory() as archive, mock.patch.dict(os.environ, {"AGENT_ARCHIVE_DIR": archive}):
            self.review(ANSWERS)
            saved = json.loads(next(Path(archive).glob("*Shadow_Review/conversation.json")).read_text())
        self.assertEqual(len(saved["messages"]), 6)


class StateTest(unittest.TestCase):
    PLAN = {"id": "R671", "name": "gdn test_aiter", "tests": [[TEST, "t"]]}
    VERDICT = {"model": "gpt-6.3-astra", "verdict": "FAIL", "patch_verdict": "FAIL", "claude": "PASS",
               "agrees": False, "disagreement": "the aiter check belongs above the Mamba2 check",
               "objections": ["stubs around the new call order — attention_hook.py:506"], "secs": 900, "cost": 3.0}

    def test_a_fail_is_recorded_and_does_not_stop_the_fix(self):
        state = {"date": "2026-12-14", "problems": {}, "events": []}
        result = autofix.AttemptResult("ready", record={"diff": DIFF, "fix": FIX}, shadow=self.VERDICT)
        autofix.record_attempt(state, "R671", self.PLAN, 1, result, NOW)
        entry = state["problems"]["R671"]
        self.assertEqual(entry["status"], "ready")
        self.assertEqual(entry["shadow"]["1"]["verdict"], "FAIL")
        event = state["events"][-1]
        self.assertEqual(event["event"],
                         "attempt 1: GPT shadow review: FAIL, disagrees with the Claude reviewer's PASS")
        self.assertIn("above the Mamba2 check", event["detail"])
        body = af_state.render_log_comment(state, "live", 3, NOW)
        self.assertIn("GPT shadow review: FAIL", body)
        self.assertEqual(af_state.load_state(body)["problems"]["R671"]["shadow"]["1"]["agrees"], False)

    def test_shadow_details_go_before_the_events(self):
        state = {"date": "2026-12-14", "problems": {"R671": {"name": "x", "status": "opened", "updated": NOW.isoformat(),
                                                             "shadow": {"1": dict(self.VERDICT)}}},
                 "events": [{"at": NOW.isoformat(), "id": "R671", "event": "e", "detail": ""}]}
        body = af_state.render_log_comment(state, "live", 3, NOW)
        with mock.patch.object(af_state, "MAX_COMMENT_CHARS", len(body) - 10):
            af_state.render_log_comment(state, "live", 3, NOW)
        self.assertNotIn("objections", state["problems"]["R671"]["shadow"]["1"])
        self.assertEqual(len(state["events"]), 1)

    def test_paths_outside_the_checkout_are_not_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "wt" / "python" / "sglang").mkdir(parents=True)
            (Path(tmp) / "secret" ).mkdir()
            (Path(tmp) / "secret" / "x.py").write_text("")
            self.assertEqual(shadow.resolve(Path(tmp) / "wt", "/a/../secret/x.py"), "")
            # An empty component would make the rest an absolute path.
            self.assertEqual(shadow.resolve(Path(tmp) / "wt", "build/" + (Path(tmp) / "secret" / "x.py").as_posix()), "")

    def test_a_long_line_is_scanned_in_linear_time(self):
        import time
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory() as tmp:
            shadow.evidence_sources(Path(tmp), [], ["A" * 60_000 + " x/y.py"])
        self.assertLess(time.monotonic() - t0, 2)

    def test_an_error_event(self):
        event, _ = shadow.summary({"error": "no LLM gateway key"})
        self.assertEqual(event, "GPT shadow review: no verdict (no LLM gateway key)")


class GatewayTest(unittest.TestCase):
    def test_key_and_url(self):
        env = {"ANTHROPIC_CUSTOM_HEADERS": "Ocp-Apim-Subscription-Key: k1", "ANTHROPIC_BASE_URL": "https://gw.example/Anthropic"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(shadow.gateway(), ("https://gw.example/Unified/v1/responses", "k1"))
        with mock.patch.dict(os.environ, {**env, "LLM_GATEWAY_KEY": "k2"}, clear=True):
            self.assertEqual(shadow.gateway()[1], "k2")
        with mock.patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(RuntimeError, "no LLM gateway key"):
            shadow.ask([])

    def test_the_stream_ends_at_the_terminal_event(self):
        done = {"type": "response.completed", "response": {"status": "completed", "model": "gpt-6.3-astra",
                                                            "usage": {"total_cost": 0.1}}}
        lines = [b'data: {"type": "response.output_text.delta", "delta": "hi"}', b"data: " + json.dumps(done).encode(),
                 b"data: [DONE]", b"data: not json"]
        resp = mock.MagicMock()
        resp.__enter__.return_value.iter_lines.return_value = iter(lines)
        with mock.patch.dict(os.environ, {"LLM_GATEWAY_KEY": "k"}), \
                mock.patch.object(shadow.requests, "post", return_value=resp):
            self.assertEqual(shadow.ask([{"role": "user", "content": "x"}])[0], "hi")
        done["response"]["model"] = "gpt-4o"
        resp.__enter__.return_value.iter_lines.return_value = iter([b"data: " + json.dumps(done).encode()])
        with mock.patch.dict(os.environ, {"LLM_GATEWAY_KEY": "k"}), \
                mock.patch.object(shadow.requests, "post", return_value=resp), \
                self.assertRaisesRegex(RuntimeError, "answered by gpt-4o"):
            shadow.ask([])

    def test_the_task_and_its_stage_messages_exist(self):
        spec = utils.AGENT_TASKS[shadow.SHADOW_TASK]
        self.assertEqual((spec.model, spec.effort, spec.github_token), ("gpt-6.3-astra", "max", False))
        self.assertIn("## CI Autofix Shadow Review", utils.agent_instructions(shadow.SHADOW_TASK))
        for name in ("ci-autofix-shadow-evidence", "ci-autofix-shadow-patch", "ci-autofix-shadow-rationale"):
            self.assertTrue(utils.load_prompt_template(name), name)


if __name__ == "__main__":
    unittest.main()
