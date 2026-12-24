"""Agent instructions: shared rules + one file per task, the model per task, the CLI flags."""

import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import utils  # noqa: E402

# Linux caps a single argv string at 128 KiB; --append-system-prompt carries the instructions.
MAX_INSTRUCTIONS_BYTES = 120_000


class TaskRegistryTest(unittest.TestCase):
    def test_every_task_the_scripts_send_is_registered(self):
        sent = set()
        for path in (ROOT / "scripts").glob("*.py"):
            sent |= set(re.findall(r'"Task: ([^"\\]+?)(?:\\n)?"', path.read_text()))
        self.assertTrue(sent)
        self.assertEqual(sent - set(utils.AGENT_TASKS), set())

    def test_every_task_file_exists_and_fits_in_one_argument(self):
        for task in utils.AGENT_TASKS:
            text = utils.agent_instructions(task)
            self.assertTrue(text.startswith("# sglang CI Bot"), task)
            self.assertIn("## Ground Rules", text, task)
            self.assertLess(len(text.encode()), MAX_INSTRUCTIONS_BYTES, task)

    def test_each_task_gets_only_its_own_methodology(self):
        text = utils.agent_instructions("PR Code Review")
        self.assertIn("## PR Code Review", text)
        self.assertNotIn("## Job Failure Analysis", text)
        self.assertNotIn("## API Mode Prompts", text)

    def test_unknown_task_fails(self):
        with self.assertRaises(RuntimeError):
            utils.agent_instructions("Something New")

    def test_ground_rules_are_short(self):
        self.assertLess(len((ROOT / "agent" / "ground-rules.md").read_bytes()), 20_000)

    def test_api_templates_moved_with_the_loader(self):
        for name in ("focused-job-analysis", "cross-job-summary", "pr-correlation",
                     "cross-run-pattern-summary", "daily-cross-workflow-summary", "pr-review-api"):
            self.assertTrue(utils.load_prompt_template(name), name)


class TaskModelTest(unittest.TestCase):
    GATEWAY = {"ANTHROPIC_BASE_URL": "https://gateway.example"}

    def test_default_tasks_use_the_runner_model(self):
        with mock.patch.dict(os.environ, self.GATEWAY, clear=True):
            self.assertIsNone(utils.task_model("Job Failure Analysis"))

    def test_sonnet_task_uses_the_alias_when_the_runner_maps_it(self):
        env = {**self.GATEWAY, "ANTHROPIC_DEFAULT_SONNET_MODEL": "Claude-Sonnet-5.5",
               "AGENT_MODEL_FAILURE_TRACKER_DATA": "sonnet"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(utils.task_model("Failure Tracker Data"), "sonnet")

    def test_unmapped_alias_falls_back_to_the_default(self):
        env = {**self.GATEWAY, "AGENT_MODEL_FAILURE_TRACKER_DATA": "sonnet"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertIsNone(utils.task_model("Failure Tracker Data"))

    def test_env_override(self):
        env = {**self.GATEWAY, "AGENT_MODEL_JOB_FAILURE_ANALYSIS": "Claude-Opus-5.5"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(utils.task_model("Job Failure Analysis"), "Claude-Opus-5.5")


class ClaudeCommandTest(unittest.TestCase):
    def run_agent(self, prompt: str, env: dict) -> list[str]:
        seen = {}

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(utils.subprocess, "run", side_effect=fake_run):
            work = Path(tmp)
            utils.claude_code_analyze(prompt, work_dir=work, context_files={"upstream/rules/a.md": "x"})
            self.assertFalse((work / ".ci-context").exists())
        return seen["cmd"]

    def test_instructions_settings_and_model(self):
        env = {"ANTHROPIC_BASE_URL": "https://gw", "ANTHROPIC_DEFAULT_SONNET_MODEL": "S",
               "AGENT_MODEL_FAILURE_TRACKER_DATA": "sonnet"}
        cmd = self.run_agent("Task: Failure Tracker Data\nDate: x", env)
        system = cmd[cmd.index("--append-system-prompt") + 1]
        self.assertIn("## Ground Rules", system)
        self.assertIn("## Failure Tracker Data", system)
        self.assertEqual(cmd[cmd.index("--setting-sources") + 1], "user")
        self.assertEqual(cmd[cmd.index("--model") + 1], "sonnet")

    def test_default_model_passes_no_flag(self):
        cmd = self.run_agent("Task: Job Failure Analysis\nJob: x", {})
        self.assertNotIn("--model", cmd)

    def test_every_task_runs_at_xhigh_except_autofix_at_max(self):
        for task, spec in utils.AGENT_TASKS.items():
            self.assertEqual(spec.effort, "max" if spec.pinned else "xhigh", task)
        cmd = self.run_agent("Task: PR CI Status Check\nPR: x", {})
        self.assertEqual(cmd[cmd.index("--effort") + 1], "xhigh")

    def test_unserved_model_retries_with_the_default(self):
        # The runners mapped sonnet to Claude-Sonnet-4.7, which the gateway no longer serves.
        cmds = []

        def fake_run(cmd, **kwargs):
            cmds.append(list(cmd))
            if "--model" in cmd:
                return subprocess.CompletedProcess(cmd, 1, stderr="", stdout=(
                    'API Error: 400 Deployment of "Claude-Sonnet-4.7" for '
                    '"AnthropicVertexChatCompletions" is not found!'))
            return subprocess.CompletedProcess(cmd, 0, stdout="votes", stderr="")

        env = {"ANTHROPIC_BASE_URL": "https://gw", "ANTHROPIC_DEFAULT_SONNET_MODEL": "Claude-Sonnet-4.7",
               "AGENT_MODEL_FAILURE_TRACKER_DATA": "sonnet"}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(utils.subprocess, "run", side_effect=fake_run):
            out = utils.claude_code_analyze("Task: Failure Tracker Data\nDate: x", work_dir=Path(tmp))
        self.assertEqual(out, "votes")
        self.assertEqual(["--model" in c for c in cmds], [True, False])

    def test_other_failures_are_not_retried(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, stdout="API Error: 500 overloaded", stderr="")

        env = {"ANTHROPIC_BASE_URL": "https://gw", "ANTHROPIC_DEFAULT_SONNET_MODEL": "S",
               "AGENT_MODEL_FAILURE_TRACKER_DATA": "sonnet"}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(utils.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(RuntimeError):
                utils.claude_code_analyze("Task: Failure Tracker Data\nx", work_dir=Path(tmp))
        self.assertEqual(len(calls), 1)

    def test_the_inferencex_agent_runs_on_its_allowlist(self):
        # It reads text anyone can write; the runner's environment holds a write PAT.
        cmd = self.run_agent("Task: InferenceX Daily Analysis\nDate: x", {})
        self.assertNotIn("--dangerously-skip-permissions", cmd)
        self.assertIn("--restricted", cmd)
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "dontAsk")
        allowed = cmd[cmd.index("--allowedTools") + 1:cmd.index("--disallowedTools")]
        self.assertEqual(tuple(allowed), utils.INFERENCEX_ANALYSIS_TOOLS)
        self.assertIn("Bash(gh-read:*)", allowed)
        # No shell, no network but gh-read, no git but git-ro (log, show, merge-base, diff and blame,
        # with no option or path that runs a command or reads a file outside the clone: grep -O,
        # blame -S/--contents, diff <outside path>, log -O<file>).
        self.assertEqual(sorted(allowed), sorted(["Read", "Grep", "Glob", "Bash(gh-read:*)", "Bash(git-ro:*)"]))
        # Direct git is denied, which Claude Code would otherwise run as read-only with no allow rule.
        denied = cmd[cmd.index("--disallowedTools") + 1:cmd.index("--model")]
        self.assertEqual(tuple(denied), (*utils.DENIED_TOOLS, "Bash(git:*)"))
        self.assertEqual(cmd[cmd.index("--model") + 1], "opus[1m]")

    def test_the_autofix_reviewers_reach_git_only_through_git_ro(self):
        # They read CI logs anyone's PR can write, and the runner's environment and files hold a
        # write PAT: `Bash(git blame:*)` let `blame -S <file>` / `--conte=<file>` read any file,
        # `Bash(git diff:*)` `git diff /proc/self/environ <file>`, `Bash(git log:*)` `-pO<file>`.
        self.assertEqual(utils.AUTOFIX_REVIEW_TOOLS, ("Read", "Grep", "Glob", "Bash(git-ro:*)"))
        for task in ("CI Autofix Review", "CI Autofix Shadow Review"):
            spec = utils.AGENT_TASKS[task]
            self.assertEqual(spec.tools, utils.AUTOFIX_REVIEW_TOOLS, task)
            self.assertEqual(spec.denied, ("Bash(git:*)",), task)
            self.assertFalse(spec.github_token, task)
            # Their instructions name git-ro, never a git command the allowlist would deny.
            text = (ROOT / "agent" / "tasks" / spec.doc).read_text(encoding="utf-8")
            self.assertIn("`git-ro diff", text, task)
            self.assertIn("`git-ro blame", text, task)
            self.assertEqual(re.findall(r"`git (?:diff|log|show|blame|grep)\b", text), [], task)

    def test_every_git_ro_agent_has_direct_git_denied(self):
        # Under dontAsk, Claude Code runs its own read-only git commands with no allow rule
        # (`git blame --ignore-revs-file <file>` among them); a deny rule wins over that. The
        # rule is `git …`, so it leaves `git-ro …`, and the fix agent's own git rules, alone.
        for task, spec in utils.AGENT_TASKS.items():
            uses_git_ro = "Bash(git-ro:*)" in spec.tools
            self.assertEqual("Bash(git:*)" in spec.denied, uses_git_ro, task)
            if uses_git_ro:
                self.assertEqual([t for t in spec.tools if t.startswith("Bash(git")], ["Bash(git-ro:*)"], task)
        self.assertEqual(utils.GIT_RO_DENIED, ("Bash(git:*)",))
        self.assertEqual(utils.AGENT_TASKS["CI Autofix"].denied, ())

    def test_the_autofix_fix_job_puts_git_ro_on_the_path(self):
        # The reviewers run in the fix job; publish runs no agent.
        workflow = (ROOT / ".github" / "workflows" / "ci-autofix.yml").read_text(encoding="utf-8")
        fix_job = workflow[workflow.index("\n  fix:\n"):workflow.index("\n  publish:\n")]
        step = fix_job.index("scripts/git_ro.py")
        self.assertIn('> "$dir/git-ro"', fix_job)
        self.assertIn('echo "$dir" >> "$GITHUB_PATH"', fix_job)
        self.assertLess(step, fix_job.index("- name: Fix\n"))

    def test_unknown_task_never_starts_the_cli(self):
        with mock.patch.object(utils.subprocess, "run", side_effect=AssertionError("must not run")):
            with self.assertRaises(RuntimeError):
                utils.claude_code_analyze("no task line", work_dir=Path(tempfile.gettempdir()))


class BrokenRepoTest(unittest.TestCase):
    def test_repo_without_a_valid_head_is_cloned_again(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd[:3])
            if cmd[:2] == ["git", "clone"]:
                (Path(cmd[-1]) / ".git").mkdir(parents=True)
            bad_head = cmd[:2] == ["git", "rev-parse"]
            return subprocess.CompletedProcess(cmd, 1 if bad_head else 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "sglang"
            (repo / ".git").mkdir(parents=True)
            (repo / "stale.txt").write_text("x")
            with mock.patch.object(utils, "AGENT_WORKSPACE", Path(tmp)), \
                    mock.patch.object(utils, "SGLANG_REPO_PATH", repo), \
                    mock.patch.object(utils.subprocess, "run", side_effect=fake_run):
                utils.ensure_sglang_repo()
            self.assertFalse((repo / "stale.txt").exists())
        self.assertEqual([c[:2] for c in calls],
                         [["git", "fetch"], ["git", "reset"], ["git", "rev-parse"], ["git", "clone"]])


class StaleClaudeMdTest(unittest.TestCase):
    def test_an_old_deployed_copy_is_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / "sglang-wt-1"
            wt.mkdir()
            (Path(tmp) / "CLAUDE.md").write_text("old full instructions")
            utils._remove_deployed_claude_md(wt)
            self.assertFalse((Path(tmp) / "CLAUDE.md").exists())
            utils._remove_deployed_claude_md(wt)  # nothing left: no error


if __name__ == "__main__":
    unittest.main()
