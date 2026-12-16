"""The CI Autofix Shadow Review: staged evidence, the recorded verdict, and that it never blocks."""

import json
import os
import subprocess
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
    block("autofix-shadow-expect", {"expected_behavior": "ReplaySSM rejects aiter verify",
                                    "defect_location": f"{HOOK}:handle_linear_attn_backend — check order"}),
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
        """The one-shot review's whole verdict (the record keeps a part); the agent cannot run here.
        ``self.full`` is the record; without a reviewed patch, that is what is returned."""
        whole, one_shot = {}, shadow.ShadowReview._one_shot

        def keep(review, *args):
            whole.update(one_shot(review, *args))
            return whole

        with mock.patch.object(shadow, "ask", self.fake_ask(answers)), \
                mock.patch.object(shadow, "claude_code_analyze", side_effect=RuntimeError("no gateway")), \
                mock.patch.object(shadow, "git", mock.Mock(return_value="old line\n" * 50)), \
                mock.patch.object(shadow.ShadowReview, "_one_shot", keep):
            r = shadow.ShadowReview(self.plan, self.wt, "abc123", self.context)
            if seen:
                r.saw(DIFF.encode(), FIX, "[Test] [AMD] gdn: Give the test a model config", CLAUDE)
            self.full = r.finish()
            return whole if seen else self.full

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
        # The record: the agent's (here its error), with the one-shot review's verdicts.
        self.assertEqual((self.full["error"], self.full["claude"]), ("RuntimeError: no gateway", "PASS"))
        self.assertEqual(self.full["one_shot"], {k: result[k] for k in shadow.ONE_SHOT_KEYS if k in result})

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
        # Stage 1 must say what the test expects and where the defect is, before the patch.
        self.sent = []
        empty = block("autofix-shadow-expect", {"expected_behavior": "x", "defect_location": " "})
        self.assertIn("no expected_behavior or defect_location", self.review([empty])["error"])

    def test_no_patch_reviewed_means_no_verdict(self):
        self.assertEqual(self.review(ANSWERS, seen=False), {})
        # A stage-1 failure is still recorded, as the one-shot review's: a missing key must not go unnoticed.
        with mock.patch.object(shadow, "render", side_effect=RuntimeError("no template")):
            result = self.review(ANSWERS, seen=False)
        self.assertEqual(list(result), ["one_shot"])
        self.assertIn("no template", result["one_shot"]["error"])
        self.assertEqual(shadow.summary(result)[0], "GPT shadow review: one-shot no verdict (RuntimeError: no template)")

    def test_objections_withdrawn_in_stage_3_are_not_recorded(self):
        final = block("autofix-shadow-review", {"verdict": "PASS", "changed": True, "objections": [],
                                                "agrees_with_reviewer": True})
        self.assertEqual(self.review([ANSWERS[0], ANSWERS[1], final])["objections"], [])

    def test_the_full_exchange_is_archived(self):
        with tempfile.TemporaryDirectory() as archive, mock.patch.dict(os.environ, {"AGENT_ARCHIVE_DIR": archive}):
            self.review(ANSWERS)
            saved = json.loads(next(Path(archive).glob("*Shadow_Review/conversation.json")).read_text())
        self.assertEqual(len(saved["messages"]), 6)


def sh(cwd: Path, *args: str) -> str:
    return git_bytes(cwd, *args).decode()


def git_bytes(cwd: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                          capture_output=True).stdout


def put(path: Path, text: str) -> None:
    path.write_bytes(text.encode())  # LF on every OS, as the patch has it


class AgentReviewTest(unittest.TestCase):
    """The three stages as one read-only agent session in the attempt's worktree."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.wt = wt = Path(self.tmp.name)
        sh(wt, "init", "-q")
        sh(wt, "config", "core.autocrlf", "false")
        (wt / "test").mkdir()
        put(wt / "test" / "test_x.py", "def test_x():\n    assert f() == 1\n")
        sh(wt, "add", "-A")
        sh(wt, "commit", "-qm", "base")
        self.base = sh(wt, "rev-parse", "HEAD").strip()
        # The reviewed patch, as staged_patch() takes it, then the fixer's later edits on top.
        put(wt / "test" / "test_x.py", "def test_x():\n    assert f(MODEL_CONFIG) == 1  # caf\xe9\n")
        (wt / "test" / "test_x.py").write_bytes((wt / "test" / "test_x.py").read_bytes().replace(b"\xc3\xa9", b"\xe9"))
        put(wt / "test" / "conftest.py", "MODEL_CONFIG = 1\n")
        sh(wt, "add", "-A")
        self.patch = git_bytes(wt, "diff", "--cached", "--binary")  # a Latin-1 byte, as staged_patch() keeps it
        sh(wt, "reset", "-q")
        put(wt / "test" / "test_x.py", "THE SECOND TURN'S EDIT\n")
        put(wt / "scratch.txt", "the fixer's notes")
        sglang = wt / ".ci-context" / "sglang"  # an attached SGLang checkout, which the fixer edited
        sglang.mkdir(parents=True)
        sh(sglang, "init", "-q")
        put(sglang / "x.py", "AS IN THE IMAGE\n")
        sh(sglang, "add", "-A")
        sh(sglang, "commit", "-qm", "image")
        put(sglang / "x.py", "THE FIXER'S EDIT\n")
        put(sglang / "new.py", "")
        put(wt / ".ci-context" / "notes.md", "THE FIXER'S NOTES")
        fixture = wt / "test" / "fixture"  # a nested checkout a test left, holding the fixed code
        fixture.mkdir()
        sh(fixture, "init", "-q")
        put(fixture / "test_x.py", "THE FIXED CODE\n")
        self.plan = {"id": "R1", "name": "test_x", "tests": [["test/test_x.py", "test_x"]]}
        self.context = {"problem.md": "# Problem\n", "logs/1.txt": "AssertionError\n",
                        "previous-attempt.md": "THE PREVIOUS FIXER'S ROOT CAUSE"}
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def fake_agent(self, answers):
        def run(prompt, work_dir, context_files=None, **kwargs):
            wt = Path(work_dir)
            self.calls.append({"prompt": prompt, "files": dict(context_files), **kwargs,
                               "test": (wt / "test" / "test_x.py").read_bytes(),
                               "staged": sh(wt, "diff", "--cached", "--name-only").split(),
                               "scratch": any((wt / p).exists() for p in ("scratch.txt", ".ci-context/notes.md", "test/fixture")),
                               "sglang": [p.name for p in sorted((wt / ".ci-context" / "sglang").glob("*.py"))],
                               "sglang_x": (wt / ".ci-context" / "sglang" / "x.py").read_text()})
            answer = answers[len(self.calls) - 1]
            if isinstance(answer, Exception):
                raise answer
            return answer
        return run

    def review(self, agent_answers, one_shot=ANSWERS):
        sent = []

        def ask(messages, timeout=0):
            sent.append(messages)
            return one_shot[len(sent) - 1], {"total_cost": 1.0}

        with mock.patch.object(shadow, "ask", ask), \
                mock.patch.object(shadow, "claude_code_analyze", side_effect=self.fake_agent(agent_answers)):
            r = shadow.ShadowReview(self.plan, self.wt, self.base, self.context)
            if r.stage1.ident:
                r.stage1.join()
            r.saw(self.patch, FIX, "[AMD] Give the test a model config", CLAUDE)
            return r.finish()

    def test_each_stage_sees_only_what_it_should(self):
        result = self.review([ANSWERS[0], ANSWERS[1], ANSWERS[2]])
        first, second, third = self.calls
        # Stage 1: the code as it failed, the attached SGLang as the image has it, the evidence only.
        self.assertEqual(first["test"], b"def test_x():\n    assert f() == 1\n")
        self.assertEqual((first["staged"], first["scratch"]), ([], False))
        self.assertEqual((first["sglang"], first["sglang_x"]), (["x.py"], "AS IN THE IMAGE\n"))
        self.assertEqual(set(first["files"]), {"problem.md", "logs/1.txt"})
        self.assertEqual(first["prompt"].splitlines()[:2], ["Task: CI Autofix Shadow Review", "Stage: 1 of 3"])
        self.assertIn("Context: .ci-context/problem.md, .ci-context/logs/ (1 files)", first["prompt"])
        # Stage 2: the reviewed patch byte for byte, applied and staged; still no account.
        self.assertIn(b"MODEL_CONFIG) == 1  # caf\xe9", second["test"])
        self.assertEqual(second["staged"], ["test/conftest.py", "test/test_x.py"])
        self.assertEqual(set(second["files"]) - set(first["files"]), {"patch.diff"})
        # Stage 3: the fixer's report, the PR draft and the Claude reviewer's verdict.
        self.assertEqual(set(third["files"]) - set(second["files"]), {"fix.json", "pr-draft.md", "review.json"})
        self.assertNotIn('"pr"', third["files"]["fix.json"])
        self.assertIn("# [AMD] Give the test a model config", third["files"]["pr-draft.md"])
        # One session, read-only by the task's tools, never the fixer's story.
        self.assertEqual(len({c["session_id"] for c in self.calls}), 1)
        self.assertEqual([c["resume"] for c in self.calls], [False, True, True])
        self.assertFalse(any("THE PREVIOUS FIXER" in json.dumps(c["files"]) for c in self.calls))
        self.assertEqual((result["verdict"], result["patch_verdict"], result["agrees"]), ("FAIL", "FAIL", False))
        self.assertNotIn("cost", result)
        # The one-shot review's verdicts are recorded next to the agent's.
        self.assertEqual(result["one_shot"], {"verdict": "FAIL", "patch_verdict": "FAIL", "agrees": False,
                                              "secs": result["one_shot"]["secs"], "cost": 3.0})
        self.assertEqual(shadow.summary(result), (
            "GPT shadow review: one-shot FAIL; agent FAIL, disagrees with the Claude reviewer's PASS",
            "the aiter check belongs above the Mamba2 check"))

    def test_an_agent_failure_is_recorded_and_never_raised(self):
        for failure in (utils.ModelUnavailable("the session log shows claude-opus-5-5"), "no block here"):
            self.calls = []
            result = self.review([ANSWERS[0], failure])
            self.assertTrue(result["error"].startswith(("ModelUnavailable", "ValueError")))
            self.assertEqual(result["one_shot"]["verdict"], "FAIL")
        self.assertEqual(shadow.summary(result), (
            "GPT shadow review: one-shot FAIL; agent no verdict (ValueError: no ```json autofix-shadow-patch``` block)", ""))

    def test_the_three_stages_share_one_timeout(self):
        clock, fake = [1000.0], self.fake_agent

        def slow(answers):
            def run(*args, **kwargs):
                clock[0] += 50
                return fake(answers)(*args, **kwargs)
            return run

        with mock.patch.object(self, "fake_agent", slow), mock.patch.object(shadow, "SHADOW_TIMEOUT_SECS", 150), \
                mock.patch.object(shadow.time, "monotonic", lambda: clock[0]):
            result = self.review([ANSWERS[0], ANSWERS[1], ANSWERS[2]])
        # The fake agent's turns take 50 s each, so stage 3 would have under a minute.
        self.assertEqual([c["timeout_secs"] for c in self.calls], [150, 100])
        self.assertEqual(result["error"], "TimeoutError: stage 3: no time left of 150 s")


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
                                                             "shadow": {"1": {**self.VERDICT, "defect": "x" * 200,
                                                                              "one_shot": {"verdict": "PASS"}}}}},
                 "events": [{"at": NOW.isoformat(), "id": "R671", "event": "e", "detail": ""}]}
        # Packing the state comes first; past that, shadow details go before any event.
        packed = af_state._render_log_comment(state, "live", 3, NOW, packed=True)
        with mock.patch.object(af_state, "MAX_COMMENT_CHARS", len(packed) - 10):
            af_state.render_log_comment(state, "live", 3, NOW)
        self.assertEqual(sorted(state["problems"]["R671"]["shadow"]["1"]),
                         ["agrees", "claude", "cost", "model", "patch_verdict", "secs", "verdict"])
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
        self.assertEqual((spec.tools, spec.gateway_path), (utils.AUTOFIX_REVIEW_TOOLS, "/Unified"))
        self.assertIn("## CI Autofix Shadow Review", utils.agent_instructions(shadow.SHADOW_TASK))
        for name in ("ci-autofix-shadow-evidence", "ci-autofix-shadow-patch", "ci-autofix-shadow-rationale"):
            self.assertTrue(utils.load_prompt_template(name), name)


if __name__ == "__main__":
    unittest.main()
