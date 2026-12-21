import hashlib
import io
import itertools
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import autofix_probe  # noqa: E402
import utils  # noqa: E402


def _utc(*args) -> float:
    return datetime(*args, tzinfo=timezone.utc).timestamp()


SATURDAY_0336 = _utc(2026, 12, 19, 3, 36)  # R10164's fix agent, inside the weekend leg's window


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

    def deadline(self, epoch=None):
        env = {k: v for k, v in autofix_probe.os.environ.items() if k != "AUTOFIX_DEADLINE"}
        if epoch is not None:
            env["AUTOFIX_DEADLINE"] = str(int(epoch))
        return mock.patch.dict(autofix_probe.os.environ, env, clear=True)

    def test_a_closed_window_that_outlasts_the_agent_is_not_waited_for(self):
        # R10164 (Dec 19): three calls of 26 minutes each, refused from 03:36 to 05:00, stopped at 05:08.
        gate = Gate(["REFUSED PR Test (AMD) starts within 35 minutes or is running"], [])
        with mock.patch.object(autofix_probe, "gate", gate), mock.patch("builtins.print") as out, \
                self.deadline(_utc(2026, 12, 19, 5, 8)), \
                mock.patch.object(autofix_probe.time, "time", return_value=SATURDAY_0336):
            self.assertEqual(autofix_probe.run(self.script, self.wt, False, "rocm10", "auto"), 2)
        self.assertEqual(len(gate.calls), 1)
        said = str(out.call_args)
        self.assertIn("probes are closed until 05:00 UTC", said)
        self.assertIn("it is 03:36 UTC; you are stopped at 05:08 UTC", said)

    def test_any_refusal_inside_a_closed_window_that_outlasts_the_agent_is_not_waited_for(self):
        # In the window the gate names what it checks first: PR Test's queued jobs, a GPU, another probe.
        gate = Gate(["REFUSED a CI job is waiting for a node"], [])
        with mock.patch.object(autofix_probe, "gate", gate), mock.patch("builtins.print") as out, \
                self.deadline(_utc(2026, 12, 19, 5, 8)), \
                mock.patch.object(autofix_probe.time, "time", return_value=_utc(2026, 12, 19, 3, 40)):
            self.assertEqual(autofix_probe.run(self.script, self.wt, False, "rocm10", "auto"), 2)
        self.assertEqual(len(gate.calls), 1)
        self.assertIn("a CI job is waiting for a node; probes are closed until 05:00 UTC", str(out.call_args))

    def test_no_probe_is_sent_too_late_to_run(self):
        gate = Gate(["REFUSED another probe is running"] * 5 + ["SUBMITTED 1"], ["DONE 0"])
        clock = [_utc(2026, 12, 16, 8, 0)]  # a Wednesday morning: no closed window
        with mock.patch.object(autofix_probe, "gate", gate), mock.patch("builtins.print") as out, \
                self.deadline(_utc(2026, 12, 16, 8, 23)), \
                mock.patch.object(autofix_probe.time, "time", lambda: clock[0]), \
                mock.patch.object(autofix_probe.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s)):
            self.assertEqual(autofix_probe.run(self.script, self.wt, False, "rocm10", "auto"), 2)
        # Asked at 08:00 and 08:02; at 08:04 a probe would have under 5 minutes before 08:08.
        self.assertEqual(len(gate.calls), 2)
        self.assertIn("it is 08:02 UTC; you are stopped at 08:23 UTC", str(out.call_args))

    def test_a_closed_window_that_ends_within_the_wait_is_waited_out_and_the_output_saved(self):
        gate = Gate(["REFUSED PR Test (AMD) starts within 35 minutes or is running", "SUBMITTED 1"], ["DONE 0"],
                    output="PROBE: crsuse2-m2m-v3-022 GPU 1 (/dev/dri/renderD136), image "
                           "rocm/sgl-dev:v1-rocm10-mi35x-20261218\nPROBE: ---- output ----\n12 passed\n"
                           "PROBE: ---- exit 0 ----")
        with mock.patch.object(autofix_probe, "gate", gate), mock.patch("builtins.print") as out, self.deadline(), \
                mock.patch.object(autofix_probe.time, "time", return_value=_utc(2026, 12, 19, 4, 50)):
            self.assertEqual(autofix_probe.run(self.script, self.wt, True, "rocm10", "auto"), 0)
        self.assertEqual(len([c for c, _ in gate.calls if c.startswith("submit")]), 2)
        self.assertIn("gpu-probe: DONE 0; it is 04:50 UTC", str(out.call_args_list[-1]))
        saved = list((self.wt / autofix_probe.PROBES_DIR).glob("probe-p*.out"))
        self.assertEqual(len(saved), 1)
        command, _, output = saved[0].read_text().partition("\n")
        self.assertRegex(command, r"^gpu-probe probe\.py --with-changes \(patch [0-9a-f]{12}\) --rocm rocm10 "
                                  r"--image rocm/sgl-dev:v1-rocm10-mi35x-20261218 at sglang [0-9a-f]{12}: DONE 0$")
        self.assertIn("12 passed", output)

    def test_a_saved_output_names_the_version_of_the_change_it_ran_with(self):
        # The hash the next attempt's previous-attempt.md compares with the change the agent left: of
        # what the gate applies (python/, test/), as the agent is told of what it leaves out.
        (self.wt / "python" / "k.py").write_text("STAGES = 2\n")
        (self.wt / "sgl-kernel").mkdir()
        (self.wt / "sgl-kernel" / "topk.cuh").write_text("mask\n")
        gate = Gate(["SUBMITTED 1"], ["DONE 0"])
        with mock.patch.object(autofix_probe, "gate", gate), mock.patch("builtins.print") as out, self.deadline():
            self.assertEqual(autofix_probe.run(self.script, self.wt, True, "rocm10", "auto"), 0)
        saved = next((self.wt / autofix_probe.PROBES_DIR).glob("probe-p*.out")).read_text().partition("\n")[0]
        applied, left_out = autofix_probe.applied_part(autofix_probe.worktree_patch(self.wt))
        self.assertIn(b"STAGES = 2", applied)
        self.assertEqual(left_out, ["sgl-kernel/topk.cuh"])
        self.assertIn(f"--with-changes (patch {hashlib.sha256(applied).hexdigest()[:12]}) --rocm rocm10", saved)
        self.assertIn("not in this probe: sgl-kernel/topk.cuh", str(out.call_args_list))

    def test_a_refusal_for_a_window_this_client_does_not_know_is_asked_again(self):
        gate = Gate(["REFUSED PR Test (AMD) starts within 35 minutes or is running", "SUBMITTED 1"], ["DONE 0"])
        with mock.patch.object(autofix_probe, "gate", gate), mock.patch("builtins.print"), self.deadline(), \
                mock.patch.object(autofix_probe.time, "time", return_value=_utc(2026, 12, 16, 8, 0)):
            self.assertEqual(autofix_probe.run(self.script, self.wt, False, "rocm10", "auto"), 0)

    def test_a_probe_still_running_when_the_agent_must_report_is_cancelled(self):
        gate = Gate(["SUBMITTED 1"], ["RUNNING"] * 1000)
        clock = itertools.count(_utc(2026, 12, 16, 8, 0), 60)
        with mock.patch.object(autofix_probe, "gate", gate), mock.patch("builtins.print") as out, \
                self.deadline(_utc(2026, 12, 16, 8, 25)), \
                mock.patch.object(autofix_probe.time, "time", side_effect=lambda: next(clock)):
            self.assertEqual(autofix_probe.run(self.script, self.wt, False, "rocm10", "auto"), 2)
        self.assertTrue(gate.calls[-1][0].startswith("cancel"))
        self.assertLessEqual(len([c for c, _ in gate.calls if c.startswith("status")]), 10)
        self.assertIn("cancelled: no result by 08:10 UTC", str(out.call_args_list))

    def test_no_probe_is_sent_in_the_agents_last_minutes(self):
        gate = Gate([], [])
        with mock.patch.object(autofix_probe, "gate", gate), mock.patch("builtins.print") as out, \
                self.deadline(_utc(2026, 12, 16, 8, 10)), \
                mock.patch.object(autofix_probe.time, "time", return_value=_utc(2026, 12, 16, 8, 0)):
            self.assertEqual(autofix_probe.run(self.script, self.wt, False, "rocm10", "auto"), 2)
        self.assertEqual(gate.calls, [])
        self.assertIn("it sends no probe after 07:50 UTC; it is 08:00 UTC; you are stopped at 08:10 UTC",
                      str(out.call_args))

    def test_run_from_a_subdirectory_it_probes_the_whole_worktree(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.wt / "python")  # the agent ran `cd python` for pytest; the documented path still works
        with mock.patch.dict(autofix_probe.os.environ, {"AUTOFIX_PROBE_KEY_FILE": "k"}), \
                mock.patch.object(sys, "argv", ["gpu-probe", ".ci-context/probes/probe.py"]), \
                mock.patch.object(autofix_probe.signal, "signal"), \
                mock.patch.object(autofix_probe, "run", return_value=0) as run:
            self.assertEqual(autofix_probe.main(), 0)
        self.assertEqual(run.call_args.args[0], self.script.resolve())
        self.assertEqual(run.call_args.args[1].resolve(), self.wt.resolve())

    def test_no_gate_call_is_tried_again_past_the_agents_last_minutes(self):
        gate = mock.Mock(side_effect=OSError("connection reset"))
        with mock.patch.object(autofix_probe, "gate", gate), self.deadline(_utc(2026, 12, 16, 8, 10)), \
                mock.patch.object(autofix_probe.time, "time", return_value=_utc(2026, 12, 16, 8, 0)):
            with self.assertRaises(OSError):
                autofix_probe.ask("status p1")
        self.assertEqual(gate.call_count, 1)

    def test_without_the_key_there_is_no_probe(self):
        with mock.patch.dict(autofix_probe.os.environ, {}, clear=True), \
                mock.patch.object(sys, "argv", ["gpu-probe", str(self.script)]), mock.patch("builtins.print") as out:
            self.assertEqual(autofix_probe.main(), 2)
        self.assertIn("no GPU access", str(out.call_args))


class ClosedWindowsTest(unittest.TestCase):
    def windows(self, start, end):
        return [(datetime.fromtimestamp(a, timezone.utc).strftime("%a %H:%M"),
                 datetime.fromtimestamp(b, timezone.utc).strftime("%H:%M"))
                for a, b in autofix_probe.closed_windows(start, end)]

    def test_the_gate_refuses_around_each_pr_test_start(self):
        self.assertEqual(self.windows(_utc(2026, 12, 19, 3, 8), _utc(2026, 12, 19, 5, 8)), [("Sat 03:25", "05:00")])
        self.assertEqual(self.windows(_utc(2026, 12, 18, 3, 8), _utc(2026, 12, 18, 5, 8)), [])
        self.assertEqual(self.windows(_utc(2026, 12, 20), _utc(2026, 12, 21)),
                         [("Sun 00:25", "02:00"), ("Sun 03:25", "05:00"), ("Sun 12:25", "14:00")])
        self.assertEqual(self.windows(_utc(2026, 12, 21, 1, 59), _utc(2026, 12, 21, 12, 25)), [("Mon 00:25", "02:00")])

    def test_the_windows_are_the_gates(self):
        gate = (ROOT / "runner" / "crusoe-probe" / "gate.sh").read_text()
        daily = [m for m, days in autofix_probe.CI_STARTS if days is None]
        before, after = autofix_probe.CLOSED_BEFORE, autofix_probe.CLOSED_AFTER
        self.assertIn(f"for start in {' '.join(map(str, daily))}; do", gate)
        self.assertIn(f"(( hm >= start - {before} && hm < start + {after} ))", gate)
        for minute, days in autofix_probe.CI_STARTS:
            if days:
                dows = " || ".join(f"dow == {d}" for d in days)
                self.assertIn(f"(( ({dows}) && hm >= {minute} - {before} && hm < {minute + after} ))", gate)


class AllowlistTest(unittest.TestCase):
    def test_the_fix_agent_may_run_gpu_probe_and_the_reviewer_may_not(self):
        self.assertIn("Bash(gpu-probe:*)", utils.AUTOFIX_TOOLS)
        self.assertNotIn("Bash(gpu-probe:*)", utils.AUTOFIX_REVIEW_TOOLS)


if __name__ == "__main__":
    unittest.main()
