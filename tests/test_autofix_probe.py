import io
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import autofix_probe  # noqa: E402
import utils  # noqa: E402


def _git_worktree(tmp: Path) -> Path:
    wt = tmp / "wt"
    wt.mkdir()
    (wt / "python").mkdir()
    (wt / "python" / "k.py").write_text("STAGES = 3\n")
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"]):
        subprocess.run(["git", *args], cwd=wt, check=True, capture_output=True)
    return wt


class Gate:
    """Answers like runner/crusoe-probe/gate.sh."""

    def __init__(self, submits, statuses, output="PROBE: ---- output ----\n1 failed\nPROBE: ---- exit 1 ----"):
        self.submits = list(submits)
        self.statuses = list(statuses)
        self.output = output
        self.calls = []

    def __call__(self, command, stdin=b""):
        self.calls.append((command, stdin))
        verb = command.split()[0]
        if verb == "submit":
            return self.submits.pop(0)
        if verb == "status":
            return self.statuses.pop(0)
        if verb == "fetch":
            return self.output
        return "CANCELLED"


class ProbeClientTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.wt = _git_worktree(self.tmp)
        (self.wt / ".ci-context" / "probes").mkdir(parents=True)
        self.script = self.wt / ".ci-context" / "probes" / "probe.py"
        self.script.write_text("print('hi')\n")
        sleep = mock.patch.object(autofix_probe.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def test_the_bundle_holds_the_script_and_with_changes_the_diff(self):
        (self.wt / "python" / "k.py").write_text("STAGES = 2\n")
        (self.wt / "python" / "new_mod.py").write_text("X = 1\n")
        with tarfile.open(fileobj=io.BytesIO(autofix_probe.bundle(self.script, self.wt, True))) as tar:
            names = tar.getnames()
            diff = tar.extractfile("patch.diff").read().decode()
        self.assertEqual(sorted(names), ["patch.diff", "probe.py"])
        self.assertIn("+STAGES = 2", diff)
        self.assertIn("new_mod.py", diff)      # new files too
        self.assertNotIn(".ci-context", diff)  # not the probe itself
        staged = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=self.wt, capture_output=True,
                                text=True).stdout
        self.assertEqual(staged, "")           # the worktree's own index is untouched
        with tarfile.open(fileobj=io.BytesIO(autofix_probe.bundle(self.script, self.wt, False))) as tar:
            self.assertEqual(tar.getnames(), ["probe.py"])

    def test_a_busy_gpu_is_asked_again_and_the_probes_exit_code_returned(self):
        gate = Gate(["REFUSED a CI job is waiting for a node", "SUBMITTED 391500"], ["PENDING", "RUNNING", "DONE 1"])
        with mock.patch.object(autofix_probe, "gate", gate), mock.patch("builtins.print") as out:
            code = autofix_probe.run(self.script, self.wt, False, "rocm10", "auto")
        self.assertEqual(code, 1)
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.wt, capture_output=True, text=True).stdout.strip()
        submit = [c for c, _ in gate.calls if c.startswith("submit")]
        self.assertEqual(len(submit), 2)
        self.assertRegex(submit[1], rf"^submit p\d+-[0-9a-f]{{6}} {sha} rocm10 auto$")
        self.assertTrue(any("1 failed" in str(c) for c in out.call_args_list))

    def test_an_exhausted_quota_is_not_retried(self):
        gate = Gate(["REFUSED the day's 40 probes are used"], [])
        with mock.patch.object(autofix_probe, "gate", gate), mock.patch("builtins.print"):
            self.assertEqual(autofix_probe.run(self.script, self.wt, False, "rocm10", "auto"), 2)
        self.assertEqual(len(gate.calls), 1)

    def test_a_probe_without_a_result_is_cancelled(self):
        gate = Gate(["SUBMITTED 1"], ["RUNNING"] * 1000)
        clock = iter(range(0, 10**7, 600))
        with mock.patch.object(autofix_probe, "gate", gate), mock.patch("builtins.print"), \
                mock.patch.object(autofix_probe.time, "time", side_effect=lambda: next(clock)):
            self.assertEqual(autofix_probe.run(self.script, self.wt, False, "rocm10", "auto"), 2)
        self.assertTrue(gate.calls[-1][0].startswith("cancel"))

    def test_a_failure_after_submitting_cancels_the_probe(self):
        gate = Gate(["SUBMITTED 1"], [])

        def flaky(command, stdin=b""):
            if command.startswith("status"):
                raise OSError("connection reset")
            return gate(command, stdin)
        with mock.patch.object(autofix_probe, "gate", side_effect=flaky), mock.patch("builtins.print"):
            with self.assertRaises(OSError):
                autofix_probe.run(self.script, self.wt, False, "rocm10", "auto")
        self.assertTrue(gate.calls[-1][0].startswith("cancel"))

    def test_a_script_in_the_worktree_outside_ci_context_is_refused(self):
        inside = self.wt / "probe.py"
        inside.write_text("print(1)\n")
        with mock.patch.dict(autofix_probe.os.environ, {"AUTOFIX_PROBE_KEY_FILE": "k"}), \
                mock.patch.object(sys, "argv", ["gpu-probe", str(inside)]), \
                mock.patch.object(autofix_probe.Path, "cwd", return_value=self.wt), \
                mock.patch("builtins.print") as out, mock.patch.object(autofix_probe, "run") as run:
            self.assertEqual(autofix_probe.main(), 2)
        run.assert_not_called()
        self.assertIn(".ci-context/probes", str(out.call_args))

    def test_without_the_key_there_is_no_probe(self):
        with mock.patch.dict(autofix_probe.os.environ, {}, clear=True), \
                mock.patch.object(sys, "argv", ["gpu-probe", str(self.script)]), mock.patch("builtins.print") as out:
            self.assertEqual(autofix_probe.main(), 2)
        self.assertIn("no GPU access", str(out.call_args))


class AllowlistTest(unittest.TestCase):
    def test_the_fix_agent_may_run_gpu_probe_and_the_reviewer_may_not(self):
        self.assertIn("Bash(gpu-probe:*)", utils.AUTOFIX_TOOLS)
        self.assertNotIn("Bash(gpu-probe:*)", utils.AUTOFIX_REVIEW_TOOLS)


if __name__ == "__main__":
    unittest.main()
