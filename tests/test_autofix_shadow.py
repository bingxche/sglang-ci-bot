"""The GPT review (task CI Autofix Shadow Review): staged evidence, its verdict, and the dispute it hands to a person."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import autofix  # noqa: E402
import autofix_config as af_config  # noqa: E402
import autofix_shadow as shadow  # noqa: E402
import autofix_state as af_state  # noqa: E402
import utils  # noqa: E402

NOW = datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)
TEST = "test/registered/attention/unittests/gdn/test_aiter.py"
HOOK = "python/sglang/srt/arg_groups/attention_hook.py"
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
            self.calls.append({"prompt": prompt, "files": dict(context_files or {}), **kwargs,
                               "test": (wt / "test" / "test_x.py").read_bytes(),
                               "staged": sh(wt, "diff", "--cached", "--name-only").split(),
                               "scratch": any((wt / p).exists() for p in ("scratch.txt", ".ci-context/notes.md", "test/fixture")),
                               "probes": (wt / ".ci-context" / "probes").exists(),
                               "sglang": [p.name for p in sorted((wt / ".ci-context" / "sglang").glob("*.py"))],
                               "sglang_x": (wt / ".ci-context" / "sglang" / "x.py").read_text()})
            answer = answers[len(self.calls) - 1]
            if isinstance(answer, Exception):
                raise answer
            return answer
        return run

    def review(self, agent_answers, again=False):
        """One review; with *again*, a second look by the same reviewer of the attempt."""
        self.calls = []
        with mock.patch.object(shadow, "claude_code_analyze", side_effect=self.fake_agent(agent_answers)):
            if not again:
                self.reviewer = shadow.ShadowReview(self.plan, self.wt, self.base, self.context)
            record, self.reasons = self.reviewer.review(self.patch, FIX, "[AMD] Give the test a model config", CLAUDE)
            return record

    def assert_patch_is_back(self):
        """The worktree holds the base commit and the reviewed patch, unstaged, as staged_patch() leaves it."""
        self.assertEqual(sh(self.wt, "diff", "--cached", "--name-only"), "")
        sh(self.wt, "add", "-A", "--", ".", ":(exclude).ci-context")
        self.assertEqual(git_bytes(self.wt, "diff", "--cached", "--binary"), self.patch)
        sh(self.wt, "reset", "-q")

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
        self.assertEqual((result["verdict"], result["patch_verdict"], result["claude"], result["agrees"]),
                         ("FAIL", "FAIL", "PASS", False))
        self.assertIn(f"{HOOK}:506", result["objections"][0])
        self.assertEqual(result["model"], "gpt-6.3-astra")
        self.assertNotIn("cost", result)
        self.assertEqual(shadow.summary(result), (
            "GPT review: FAIL, disagrees with the Claude reviewer's PASS",
            "the aiter check belongs above the Mamba2 check"))
        # The fixer gets each objection with its evidence; the patch is back for its revision.
        self.assertEqual(self.reasons, [f"stubs around the product's new call order ({HOOK}:506)"])
        self.assert_patch_is_back()

    def test_a_second_look_sees_its_first_verdict_in_full_only_in_stage_3(self):
        many = block("autofix-shadow-review", {"verdict": "FAIL", "changed": False, "objections": [
            {"claim": f"objection {i}: " + "x" * 300, "evidence": f"{HOOK}:{i}"} for i in range(5)]})
        self.review([ANSWERS[0], ANSWERS[1], many])
        first = self.reasons
        self.assertEqual((len(first), len(self.review(ANSWERS, again=True)["objections"])), (5, 1))
        self.assertEqual([("previous-review.json" in c["files"]) for c in self.calls], [False, False, True])
        previous = json.loads(self.calls[2]["files"]["previous-review.json"])
        self.assertEqual((previous["verdict"], previous["objections"]), ("FAIL", first))  # every one, uncut
        passed = block("autofix-shadow-review", {"verdict": "PASS", "changed": False, "objections": [],
                                                 "agrees_with_reviewer": True})
        self.review([ANSWERS[0], ANSWERS[1], passed])
        self.assertEqual(self.reasons, [])  # a PASS sends nothing back

    def test_the_fixers_probes_skip_the_review_and_are_back_after_it(self):
        probe = self.wt / ".ci-context" / "probes" / "repro.py"
        probe.parent.mkdir(parents=True)
        put(probe, "THE FIXER'S PROBE\n")
        self.review(ANSWERS)
        self.assertEqual([c["probes"] for c in self.calls], [False, False, False])
        self.assertEqual(probe.read_text(), "THE FIXER'S PROBE\n")
        self.assert_patch_is_back()

    def test_a_worktree_that_cannot_be_put_back_ends_the_attempt(self):
        real_git = shadow.git

        def git(wt, *args, **kwargs):
            if args == ("apply", "-"):  # putting the patch back, not staging it for stage 2
                raise subprocess.TimeoutExpired("git apply", 300)
            return real_git(wt, *args, **kwargs)

        with mock.patch.object(shadow, "git", side_effect=git), \
                self.assertRaisesRegex(RuntimeError, "putting the fixer's worktree back"):
            self.review(ANSWERS)

    def test_an_agent_failure_is_recorded_and_an_unserved_model_raised(self):
        # A timeout or a failed run is recorded as it is, never asked again; the patch is back either way.
        for failure in (RuntimeError("Claude Code timed out after 900s"),
                        RuntimeError("Claude Code exited 1.\nstderr: API Error: 503\nstdout: "),
                        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")):  # the harness's, not a block
            result = self.review([ANSWERS[0], failure])
            self.assertEqual(result["error"], f"{failure.__class__.__name__}: {failure}"[:300])
            self.assertEqual((set(result), len(self.calls)), ({"model", "error", "secs", "claude"}, 2))
            self.assertEqual(self.reasons, [])
            self.assert_patch_is_back()
        # A model the gateway does not serve is the attempt's, as for the Claude agents (model-unavailable).
        with self.assertRaises(utils.ModelUnavailable):
            self.review([ANSWERS[0], utils.ModelUnavailable("the session log shows claude-opus-5-5")])
        self.assert_patch_is_back()
        # A block missing again: both errors.
        result = self.review([ANSWERS[0], "no block here", utils.NoReply("Claude Code exited 0.")])
        self.assertEqual(result["error"], "ValueError: no ```json autofix-shadow-patch``` block; "
                                          "asked again: NoReply: Claude Code exited 0.")
        self.assertEqual((result["follow_ups"], len(self.calls)), (["patch"], 3))
        self.assertEqual(shadow.summary(result)[0], "GPT review: no verdict (ValueError: no ```json "
                                                    "autofix-shadow-patch``` block; asked again: NoReply: Clau)")
        with self.assertRaises(utils.ModelUnavailable):
            self.review([ANSWERS[0], "no block here", utils.ModelUnavailable("the session log shows no model")])
        result = self.review([ANSWERS[0], "no block here", OSError(28, "No space left on device")])
        self.assertEqual(result["error"], "ValueError: no ```json autofix-shadow-patch``` block; "
                                          "asked again: OSError: [Errno 28] No space left on device")
        # A block of an unexpected shape is a missing verdict or a shorter record, not a crashed attempt.
        odd = block("autofix-shadow-review", {"verdict": "FAIL", "objections": {"claim": "one"}, "agrees_with_reviewer": 1})
        result = self.review([ANSWERS[0], ANSWERS[1], odd])
        self.assertEqual((result["objections"], result["agrees"]), (["one — "], None))
        with mock.patch.object(shadow, "compact", side_effect=TypeError("bad")):
            self.assertEqual(self.review(ANSWERS)["error"], "TypeError: bad")

    def test_a_stage_it_cannot_judge_is_no_verdict(self):
        unknown = block("autofix-shadow-patch", {"verdict": "UNKNOWN", "disagreement": "cannot see the kernel source"})
        result = self.review([ANSWERS[0], unknown])
        self.assertEqual((result["error"], len(self.calls), self.reasons),
                         ("CannotJudge: stage 2: cannot see the kernel source", 2, []))  # not asked again, nothing to fix
        self.assert_patch_is_back()

    def test_a_verdict_must_be_pass_or_fail(self):
        final = block("autofix-shadow-review", {"objections": []})
        self.assertIn("no PASS/FAIL verdict", self.review([ANSWERS[0], ANSWERS[1], final, final])["error"])
        # Stage 1 must say what the test expects and where the defect is, before the patch.
        empty = block("autofix-shadow-expect", {"expected_behavior": "x", "defect_location": " "})
        self.assertIn("no expected_behavior or defect_location", self.review([empty, empty])["error"])
        self.assertEqual(len(self.calls), 2)

    def test_an_empty_or_unreadable_reply_is_asked_once_more(self):
        empty = utils.NoReply("Claude Code exited 0.\nstderr: \nstdout: ")
        result = self.review([ANSWERS[0], "no block here", ANSWERS[1], empty, ANSWERS[2]])
        self.assertEqual((result["verdict"], result["patch_verdict"], result["follow_ups"]),
                         ("FAIL", "FAIL", ["patch", "final"]))
        asked = [self.calls[2], self.calls[4]]
        self.assertEqual([c["prompt"].splitlines() for c in asked], [
            ["Task: CI Autofix Shadow Review", "Stage: 2 of 3", "Follow-up: block",
             "Error: no ```json autofix-shadow-patch``` block"],
            ["Task: CI Autofix Shadow Review", "Stage: 3 of 3", "Follow-up: block", "Error: empty reply"]])
        for c, stage in zip(asked, (self.calls[1], self.calls[3])):
            self.assertEqual((c["session_id"], c["resume"], c["tools"], c["max_turns"], c["files"]),
                             (self.calls[0]["session_id"], True, ("Read",), shadow.FOLLOW_UP_MAX_TURNS, stage["files"]))
        # The patch is applied once: the follow-up finds the worktree as stage 2 left it.
        self.assertEqual(self.calls[2]["staged"], self.calls[1]["staged"])

    def timed_review(self, answers, budget: int) -> dict:
        """review() on a fake clock: each agent call takes 50 s of a *budget*-second shared timeout."""
        clock, fake = [1000.0], self.fake_agent

        def slow(answers):
            def run(*args, **kwargs):
                clock[0] += 50
                return fake(answers)(*args, **kwargs)
            return run

        with mock.patch.object(self, "fake_agent", slow), mock.patch.object(shadow, "SHADOW_TIMEOUT_SECS", budget), \
                mock.patch.object(shadow.time, "monotonic", lambda: clock[0]):
            return self.review(answers)

    def test_no_follow_up_without_a_minute_left(self):
        result = self.timed_review([ANSWERS[0], "no block here"], 150)
        # 50 s left after stage 2: the stage's own error stands, and nothing was asked again.
        self.assertEqual((result["error"], len(self.calls)), ("ValueError: no ```json autofix-shadow-patch``` block", 2))
        self.assertNotIn("follow_ups", result)

    def test_a_follow_up_keeps_to_the_shared_timeout(self):
        result = self.timed_review([ANSWERS[0], "no block here", ANSWERS[1], ANSWERS[2]], 300)
        self.assertEqual([c["timeout_secs"] for c in self.calls], [300, 250, 200, 150])
        self.assertEqual((result["verdict"], result["follow_ups"]), ("FAIL", ["patch"]))

    def test_objections_withdrawn_in_stage_3_are_not_recorded(self):
        final = block("autofix-shadow-review", {"verdict": "PASS", "changed": True, "objections": [],
                                                "agrees_with_reviewer": True})
        self.assertEqual(self.review([ANSWERS[0], ANSWERS[1], final])["objections"], [])

    def test_the_three_stages_share_one_timeout(self):
        result = self.timed_review([ANSWERS[0], ANSWERS[1], ANSWERS[2]], 150)
        # The fake agent's turns take 50 s each, so stage 3 would have under a minute.
        self.assertEqual([c["timeout_secs"] for c in self.calls], [150, 100])
        self.assertEqual(result["error"], "TimeoutError: stage 3: no time left of 150 s")


class StateTest(unittest.TestCase):
    PLAN = {"id": "R671", "name": "gdn test_aiter", "tests": [[TEST, "t"]]}
    VERDICT = {"model": "gpt-6.3-astra", "verdict": "FAIL", "patch_verdict": "FAIL", "claude": "PASS",
               "agrees": False, "disagreement": "the aiter check belongs above the Mamba2 check",
               "objections": ["stubs around the new call order — attention_hook.py:506"], "secs": 900}

    def test_a_dispute_publishes_nothing_and_asks_the_owner(self):
        state = af_state.new_day_state({}, "2026-12-14", NOW)
        record = {"base_sha": "0123456789abcdef", "title": "[AMD] Give the test a model config", "diff": DIFF,
                  "claude": {"verdict": "PASS", "checks": {"root_cause": "the hook's call order, says @someone"}},
                  "gpt": ["stubs around the new call order (attention_hook.py:506)"]}
        result = autofix.AttemptResult("disputed", "GPT review: stubs around the new call order", record=record,
                                       shadow={**self.VERDICT, "turn": 2})
        autofix.record_attempt(state, "R671", self.PLAN, 1, result, NOW)
        entry = state["problems"]["R671"]
        self.assertEqual((entry["status"], entry["reason"]), ("gave-up", "GPT review: stubs around the new call order"))
        self.assertEqual(entry["shadow"]["1"]["verdict"], "FAIL")
        self.assertEqual([e["event"] for e in state["events"]], [
            "attempt 1: the reviewers disagree; not published, for the user to decide",
            "attempt 1: GPT review (turn 2): FAIL, disagrees with the Claude reviewer's PASS"])
        self.assertEqual(state["pending_disputes"], [{"id": "R671", "name": "gdn test_aiter", "attempt": 1, **record}])
        body = af_state.render_log_comment(state, "live", 3, NOW)
        self.assertIn("GPT review (turn 2): FAIL", body)
        self.assertEqual(af_state.load_state(body)["problems"]["R671"]["shadow"]["1"]["agrees"], False)

        # The publish job posts the notice; one that failed waits in the state for the next tick.
        posted, failures = [], [requests.ConnectionError("reset")]

        def post(token, repo, num, body):
            if af_state.DISPUTE_MARKER in body and failures:
                raise failures.pop()
            posted.append(body)
            return {"id": len(posted)}

        state = self.publish(state, post, posted)
        self.assertEqual((len(posted), [d["id"] for d in state["pending_disputes"]]), (1, ["R671"]))
        state = self.publish(state, post, posted)
        notice, log = posted[1], posted[2]
        self.assertFalse(state.get("pending_disputes"))
        self.assertIn(af_state.LOG_MARKER, log)
        self.assertTrue(notice.startswith(af_state.DISPUTE_MARKER + "\n<!-- R671 -->\n@bingxche AMD CI autofix: "))
        self.assertIn("- root_cause: the hook's call order, says @\u2060someone", notice)  # pings only the owner
        self.assertIn("- stubs around the new call order (attention_hook.py:506)", notice)
        self.assertIn("```diff\n" + DIFF.rstrip("\n") + "\n```\n", notice)
        self.assertIn("https://github.com/o/r/issues/5", notice)

    def publish(self, state: dict, post, posted: list, comments=()) -> dict:
        """A publish job on *state* whose comments go through *post* (into *posted*); the state it wrote."""
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.multiple(autofix, find_log_comment=mock.Mock(return_value=None), ensure_sglang_repo=mock.Mock(),
                                    pr_template=mock.Mock(return_value=""), post_comment=post,
                                    get_issue_comments=mock.Mock(return_value=list(comments)),
                                    update_open_prs=mock.Mock(return_value=None)):
            autofix.save_handoff(Path(tmp), 5, state)
            autofix.publish_phase("t", "o/r", "live", 3, mock.Mock(), Path(tmp), NOW)
        return af_state.load_state(posted[-1])

    def test_a_dispute_notice_is_posted_once_and_given_up_after_its_tries(self):
        dispute = {"id": "R671", "name": "x", "attempt": 1, "diff": DIFF, "gpt": ["no"], "claude": {}}
        day = af_state.new_day_state({}, "2026-12-14", NOW)
        posted = []

        def post(token, repo, num, body):
            posted.append(body)
            return {"id": len(posted)}

        # A post that failed but landed is found on its issue and not posted again.
        landed = {"body": f"{af_state.DISPUTE_MARKER}\n<!-- R671 -->\n@bingxche AMD CI autofix: …"}
        state = self.publish({**day, "pending_disputes": [{**dispute, "tries": 1, "issue": 4}]}, post, posted, [landed])
        self.assertEqual(([af_state.DISPUTE_MARKER in b for b in posted], state.get("pending_disputes")), ([False], None))

        # A malformed entry (one another comment's marker could carry) is dropped, not a crash.
        state = self.publish({**day, "pending_disputes": [{}, "R1", {"name": "no id"}]}, post, posted)
        self.assertEqual((posted[-1].startswith(af_state.LOG_MARKER), state.get("pending_disputes")), (True, None))

        # Any failure (a 422, a record that cannot be rendered) leaves the tick to write its state; after
        # DISPUTE_TRIES ticks the notice is given up, and the day's log says so.
        def refuse(token, repo, num, body):
            if af_state.DISPUTE_MARKER in body:
                raise AttributeError("'list' object has no attribute 'items'")
            return post(token, repo, num, body)

        state = {**day, "pending_disputes": [{**dispute, "diff": DIFF * 1000, "diff_chars": len(DIFF) * 1000}]}
        for tick in range(1, af_config.DISPUTE_TRIES + 1):
            state = self.publish(state, refuse, posted)
            self.assertIn(af_state.LOG_MARKER, posted[-1])
            self.assertEqual([(d.get("tries"), d.get("issue"), len(d["diff"])) for d in state.get("pending_disputes") or []],
                             [(tick, 5, af_config.MAX_STATE_DIFF)] if tick < af_config.DISPUTE_TRIES else [])
        self.assertEqual(state["events"][-1]["event"], "the dispute notice was not posted after 3 tries")
        # A notice still waiting is carried into the next day.
        waiting = {**dispute, "tries": 1, "issue": 4}
        self.assertEqual(af_state.new_day_state({"pending_disputes": [waiting]}, "2026-12-15", NOW)["pending_disputes"],
                         [waiting])

    def test_a_dispute_notice_fences_any_patch_and_pings_only_the_owner(self):
        diff = "+    x = 1\n+    ````python\n+    @pytest.mark.skip\n"
        notice = af_state.render_dispute_notice({"id": "R1", "diff": diff, "gpt": []}, "u")
        self.assertIn("`````diff\n" + diff.rstrip("\n") + "\n`````\n", notice)  # longer than any fence inside
        self.assertIn("- (no objection given)", notice)
        self.assertIn("- (no checks given)", notice)
        notice = af_state.render_dispute_notice({
            "id": "R1", "repo": "sgl-project/sgl-amd-mono", "base_sha": "abcdef123456", "diff": diff, "diff_chars": 99_999,
            "gpt": ["adds `+    @pytest.mark.skip` for @alice"], "claude": {"checks": ["root cause ok"]}}, "u")
        self.assertIn("- adds `+    @\u2060pytest.mark.skip` for @\u2060alice", notice)  # GitHub links neither
        self.assertIn(f"The patch, on sgl-project/sgl-amd-mono at abcdef1234; its first {len(diff)} of 99,999 characters",
                      notice)
        self.assertIn("- (no checks given)", notice)
        lossy = af_state.render_dispute_notice({"id": "R1", "diff": diff, "lossy": True}, "u")
        self.assertIn("not UTF-8, so shown with replacement characters", lossy)

    def test_the_log_comment_is_the_one_that_starts_with_its_marker(self):
        notice = {"body": af_state.DISPUTE_MARKER + "\n```diff\n+" + af_state.LOG_MARKER + "\n```"}
        log = {"body": af_state.LOG_MARKER + "\n### CI autofix"}
        with mock.patch.object(af_state, "get_issue_comments", return_value=[notice, log]):
            self.assertIs(af_state.find_log_comment("t", "o/r", 5), log)

    def test_shadow_details_go_before_the_events(self):
        # A record of Dec 17 also holds the one-shot review's verdicts, which go too.
        state = {"date": "2026-12-14", "problems": {"R671": {"name": "x", "status": "opened", "updated": NOW.isoformat(),
                                                             "shadow": {"1": {**self.VERDICT, "defect": "x" * 200,
                                                                              "one_shot": {"verdict": "PASS"}}}}},
                 "events": [{"at": NOW.isoformat(), "id": "R671", "event": "e", "detail": ""}]}
        # Packing the state comes first; past that, shadow details go before any event.
        packed = af_state._render_log_comment(state, "live", 3, NOW, packed=True)
        with mock.patch.object(af_state, "MAX_COMMENT_CHARS", len(packed) - 10):
            af_state.render_log_comment(state, "live", 3, NOW)
        self.assertEqual(sorted(state["problems"]["R671"]["shadow"]["1"]),
                         ["agrees", "claude", "model", "patch_verdict", "secs", "verdict"])
        self.assertEqual(len(state["events"]), 1)

    def test_an_error_event(self):
        event, _ = shadow.summary({"error": "TimeoutError: stage 3: no time left of 1200 s"})
        self.assertEqual(event, "GPT review: no verdict (TimeoutError: stage 3: no time left of 1200 s)")
        # The harness's error spans lines (stderr, stdout); the event stays one list item.
        event, _ = shadow.summary({"error": "RuntimeError: Claude Code exited 0.\nstderr: x\n\n```\nstdout: "})
        self.assertEqual(event, "GPT review: no verdict (RuntimeError: Claude Code exited 0. stderr: x ``` stdout:)")


class ReasonsTest(unittest.TestCase):
    def test_the_fixer_gets_every_objection_in_full(self):
        stage2 = {"verdict": "FAIL", "objections": [{"claim": "stub", "evidence": "a.py:1"}]}
        # Stage 3 keeps the FAIL but lists nothing: stage 2's objections, not "no objection given".
        self.assertEqual(shadow.reasons_of({"verdict": "FAIL", "objections": []}, stage2), ["stub (a.py:1)"])
        final = {"verdict": "FAIL", "objections": [{"claim": "stub", "evidence": "a.py:1", "fix": "reject first"}]}
        self.assertEqual(shadow.reasons_of(final, stage2), ["stub (a.py:1) — fix: reject first"])

    def test_no_earlier_block_stands_in_for_a_broken_last_one(self):
        name = "autofix-shadow-review"
        changed = f"```json {name}\n{{\"verdict\": \"PASS\"}}\n```\nOn second thought:\n```json {name}\n{{\"verdict\": \"FA"
        with self.assertRaises(ValueError):
            shadow.parse_block(changed, name)
        self.assertEqual(shadow.parse_block(changed + 'IL"}\n```\n', name), {"verdict": "FAIL"})


class GatewayTest(unittest.TestCase):
    """gateway_serves(): asked before an attempt, whose GPT review would come only after the fix work."""

    def serves(self, response=None, error=None, base="https://gw.example/Anthropic"):
        get = mock.Mock(side_effect=error, return_value=response)
        env = {"ANTHROPIC_BASE_URL": base, "ANTHROPIC_CUSTOM_HEADERS": "Ocp-Apim-Subscription-Key: k"}
        with mock.patch.dict(os.environ, env), mock.patch.object(utils.requests, "get", get):
            return utils.gateway_serves(shadow.SHADOW_TASK), get

    @staticmethod
    def ok(data) -> mock.Mock:
        return mock.Mock(status_code=200, **{"json.return_value": data})

    def test_the_gateways_model_list(self):
        served, get = self.serves(self.ok({"data": [{"id": "gpt-6.2-astra"}, {"id": "gpt-6.3-astra"}]}))
        self.assertTrue(served)
        self.assertEqual((get.call_args.args[0], get.call_args.kwargs["headers"]),
                         ("https://gw.example/Unified/v1/models", {"Ocp-Apim-Subscription-Key": "k"}))
        self.assertFalse(self.serves(self.ok({"data": [{"id": "gpt-6.3-astra-mini"}]}))[0])
        # A gateway that cannot be asked, or none configured, is taken as serving it: the run finds out.
        self.assertTrue(self.serves(error=requests.ConnectionError("reset"))[0])
        for data in ({"data": []}, {"models": ["x"]}, {"data": [{"id": "a"}], "has_more": True}, {"data": [{"id": None}]}):
            self.assertTrue(self.serves(self.ok(data))[0], data)
        self.assertTrue(self.serves(self.ok({"data": ["gpt-6.3-astra"]}))[0])
        served, get = self.serves(base="")
        self.assertEqual((served, get.call_count), (True, 0))
        # A redirect is not followed: the gateway key would go to its target.
        served, get = self.serves(mock.Mock(status_code=302))
        self.assertEqual((served, get.call_args.kwargs["allow_redirects"]), (True, False))


class TaskTest(unittest.TestCase):
    def test_the_task(self):
        spec = utils.AGENT_TASKS[shadow.SHADOW_TASK]
        self.assertEqual((spec.model, spec.effort, spec.github_token), ("gpt-6.3-astra", "max", False))
        self.assertEqual((spec.tools, spec.gateway_path), (utils.AUTOFIX_REVIEW_TOOLS, "/Unified"))
        self.assertIn("## CI Autofix Shadow Review", utils.agent_instructions(shadow.SHADOW_TASK))


if __name__ == "__main__":
    unittest.main()
