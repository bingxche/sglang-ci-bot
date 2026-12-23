import fnmatch
import hashlib
import importlib.util
import io
import itertools
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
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

    def main_with(self, *args, found=""):
        with mock.patch.dict(autofix_probe.os.environ, {"AUTOFIX_PROBE_KEY_FILE": "k", "AUTOFIX_PROBE_MODELS": found}), \
                mock.patch.object(sys, "argv", ["gpu-probe", str(self.script), *args]), \
                mock.patch.object(autofix_probe.signal, "signal"), mock.patch("builtins.print") as out, \
                mock.patch.object(autofix_probe, "run", return_value=0) as run:
            return autofix_probe.main(), run, str(out.call_args_list)

    def test_the_agents_models_go_first_then_the_failing_logs_up_to_what_the_gate_takes(self):
        found = " ".join(f"org/m{i}" for i in range(8))
        code, run, _ = self.main_with("--model", "OpenMOSS-Team/MOVA-360p", "--model", "org/m1", found=found)
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.args[5], ["OpenMOSS-Team/MOVA-360p", "org/m1", "org/m0", "org/m2", "org/m3",
                                                 "org/m4", "org/m5", "org/m6"])
        self.assertEqual(self.main_with()[1].call_args.args[5], [])

    def test_a_model_that_is_no_hub_id_is_refused_before_anything_is_sent(self):
        for bad in (["../../etc"], ["a/b/c"], ["org--x/y"], ["-x/y"], ["x/y."], [f"o/m{i}" for i in range(9)]):
            code, run, out = self.main_with(*[f"--model={m}" for m in bad])
            self.assertEqual(code, 2, bad)
            run.assert_not_called()
            self.assertIn("--model takes up to 8 Hub models", out)

    def test_the_models_reach_the_gate_and_the_saved_output_names_them(self):
        output = ("PROBE: v3-022 GPU 0 (/dev/dri/renderD128), image rocm/sgl-dev:x\n"
                  "PROBE: model OpenMOSS-Team/MOVA-360p: fetched, 72.4 GiB in 41 s")
        gate = Gate(["SUBMITTED 1"], ["DONE 0"], output=output)
        with mock.patch.object(autofix_probe, "gate", gate), mock.patch("builtins.print"):
            self.assertEqual(autofix_probe.run(self.script, self.wt, False, "rocm10", "auto",
                                               ["OpenMOSS-Team/MOVA-360p"]), 0)
        with tarfile.open(fileobj=io.BytesIO(gate.calls[0][1])) as tar:
            self.assertEqual(sorted(tar.getnames()), ["models.txt", "probe.py"])
            self.assertEqual(tar.extractfile("models.txt").read(), b"OpenMOSS-Team/MOVA-360p\n")
        saved = next((self.wt / autofix_probe.PROBES_DIR).glob("probe-*.out")).read_text()
        self.assertRegex(saved.splitlines()[0], r"--image rocm/sgl-dev:x at sglang \w{12}: DONE 0 "
                                                r"\(models: OpenMOSS-Team/MOVA-360p\)$")  # the status first


class ProbeModelsTest(unittest.TestCase):
    def test_the_models_a_failing_test_loads_not_every_model_a_log_lists(self):
        log = "\n".join([
            "command=sglang serve --model-path Qwen/Qwen3-8B --speculative-draft-model-path "
            "lmsys/sglang-EAGLE3-LLaMA3.1-Instruct-8B --host 127.0.0.1 --port 21000",
            "server_args={'model_path': 'meta-llama/Llama-3.1-8B-Instruct', 'tokenizer_path': "
            "'meta-llama/Llama-3.1-8B-Instruct', 'tokenizer_mode': 'auto'}",
            "'[Errno -3] Temporary failure in name resolution' thrown while requesting HEAD "
            "https://huggingface.co/Wan-AI/Wan2.1-T2V-1.3B-Diffusers/resolve/main/model_index.json",
            "E   ValueError: Model OpenMOSS-Team/MOVA-360p not found in local cache and download=False.",
            "FileNotFoundError: /sgl-data/hf-cache/hub/models--Tongyi-MAI--Z-Image-Turbo/snapshots/f332/vae",
            "Repository Not Found for url: https://huggingface.co/api/models/acme/gone-model.",
            # R10164's job lists the whole ARC cache: none of these is a model its tests loaded
            "drwxr-xr-x   6 root root   0 Jun 26 14:23 models--Lightricks--LTX-2",
            "--model-path /data/models/x --model-impl auto https://huggingface.co/datasets/openai/gsm8k "
            "https://huggingface.co/docs/hub/index",
            "21G /sgl-data/hf-cache/hub/models--Wan-AI--Wan2.2-T2V-A14B-Diffusers",  # du of the cache
            "GET https://cdn-lfs-us-1.huggingface.co/repos/96/91/abc?response-content-disposition=x",
            "command=sglang serve --model-path /sgl-data/hf-cache/hub/models--Qwen--Qwen3-0.6B/snapshots/c1899de2 --tp 1",
        ])
        self.assertEqual(autofix_probe.probe_models([log]), [
            "Qwen/Qwen3-8B", "lmsys/sglang-EAGLE3-LLaMA3.1-Instruct-8B", "meta-llama/Llama-3.1-8B-Instruct",
            "Wan-AI/Wan2.1-T2V-1.3B-Diffusers", "OpenMOSS-Team/MOVA-360p", "Tongyi-MAI/Z-Image-Turbo",
            "acme/gone-model", "Qwen/Qwen3-0.6B"])
        check = "\u2713 amd/GLM-5.2-MXFP4 is already cached at /sgl-data/hf-cache/hub/models--amd--GLM-5.2-MXFP4; no download"
        self.assertEqual(autofix_probe.probe_models([check]), ["amd/GLM-5.2-MXFP4"])  # AMD CI's check_hf_cache_space.sh
        many = [f"command=sglang serve --model-path org/m{i}\n" for i in range(12)]
        self.assertEqual(autofix_probe.probe_models(many), [f"org/m{i}" for i in range(autofix_probe.MAX_MODELS)])

    def test_the_gate_and_the_fetch_take_the_ids_the_client_sends(self):
        gate = (ROOT / "runner" / "crusoe-probe" / "gate.sh").read_text()
        self.assertIn(f"\nMAX_MODELS={autofix_probe.MAX_MODELS} ", gate)
        regex = re.search(r"^MODEL_RE='([^']+)'$", gate, re.M).group(1)
        self.assertEqual(regex, "^" + autofix_probe.MODEL_RE.pattern.replace("(?:", "(") + "$")
        self.assertEqual(_fetch_module().MODEL_RE.pattern, autofix_probe.MODEL_RE.pattern)
        ids = ["Qwen/Qwen3-8B", "OpenMOSS-Team/MOVA-360p", "a/b", "a_b/c.d-e", "../x", "a/b/c", "a--b/c", "a/b..c",
               "-a/b", "a/b-", "a/b.", "a /b", "a/b;id", "a/" + "b" * 96, "a/" + "b" * 97, ""]
        checked = subprocess.run(
            ["bash", "-c", 'for m in "$@"; do [[ "$m" =~ $RE && "$m" != *--* && "$m" != *..* ]] && echo 1 || echo 0; done',
             "-", *ids], env={**os.environ, "RE": regex}, capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual(checked, ["1" if autofix_probe.is_model(m) else "0" for m in ids])
        self.assertEqual(checked[:6], ["1"] * 4 + ["0"] * 2)


NO = "not fetched: not an open model on the Hub (private and gated ones are not fetched)"


def _fetch_module():
    spec = importlib.util.spec_from_file_location("probe_fetch", ROOT / "runner" / "crusoe-probe" / "fetch.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FetchTest(unittest.TestCase):
    """runner/crusoe-probe/fetch.py, with a stand-in for the Hub."""

    def setUp(self):
        self.f = _fetch_module()
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        self.f.MODELS, self.f.CI_HUB = tmp / "models", tmp / "ci-hub"
        self.f.HUB, self.f.USED = self.f.MODELS / "hub", self.f.MODELS / "used"
        self.f.MAX_MODEL_BYTES, self.f.MAX_TOTAL_BYTES = 60, 100
        self.repos, self.private, self.gated, self.downloads = {}, set(), set(), []
        self.hub = SimpleNamespace(HfApi=lambda: SimpleNamespace(model_info=self.model_info),
                                   snapshot_download=self.snapshot_download)
        for patcher in (mock.patch.dict(sys.modules, {"huggingface_hub": self.hub}),
                        mock.patch.object(self.f.shutil, "disk_usage", return_value=SimpleNamespace(total=10**15, free=10**15))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def model_info(self, repo, files_metadata, timeout):
        self.assertGreater(timeout, 0)  # huggingface_hub waits forever by default: one stalled call ate all 10 minutes
        if repo not in self.repos:
            raise type("RepositoryNotFoundError", (Exception,), {})(f"404 Client Error. Repository Not Found: {repo}")
        return SimpleNamespace(sha="rev1", private=repo in self.private, gated="manual" if repo in self.gated else False,
                               siblings=[SimpleNamespace(rfilename=f, size=n) for f, n in self.repos[repo].items()])

    def snapshot_download(self, repo, revision, cache_dir, ignore_patterns, max_workers, skip=()):
        self.downloads.append(repo)
        snapshot = Path(cache_dir) / self.f.folder(repo) / "snapshots" / revision
        for name, nbytes in self.repos[repo].items():
            if name in skip or any(fnmatch.fnmatch(name, p) for p in ignore_patterns):
                continue
            for path in (Path(cache_dir) / self.f.folder(repo) / "blobs" / name.replace("/", "_"), snapshot / name):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"x" * nbytes)  # the blob, and a copy where the Hub puts a link
        return str(snapshot)

    def cached(self, repo, nbytes, days_ago):  # a model an earlier probe fetched
        self.repos[repo] = {"model.safetensors": nbytes}
        blob = self.f.HUB / self.f.folder(repo) / "blobs" / "b"
        blob.parent.mkdir(parents=True, exist_ok=True)
        blob.write_bytes(b"x" * nbytes)
        link = self.f.HUB / self.f.folder(repo) / "snapshots" / "rev1" / "model.safetensors"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.touch()  # where the Hub puts a link to the blob
        self.f.USED.mkdir(parents=True, exist_ok=True)
        marker = self.f.USED / self.f.folder(repo)
        marker.write_text("rev1\n")
        when = time.time() - days_ago * 86400
        os.utime(marker, (when, when))

    def in_ci(self, repo, *names, main="rev1"):
        snapshot = self.f.CI_HUB / self.f.folder(repo) / "snapshots" / "rev1"
        snapshot.mkdir(parents=True)
        for name in names:
            (snapshot / name).write_text("{}")
        (self.f.CI_HUB / self.f.folder(repo) / "refs").mkdir()
        (self.f.CI_HUB / self.f.folder(repo) / "refs" / "main").write_text(main)

    def run_fetch(self, *repos):
        with mock.patch("builtins.print") as out:
            self.f.main(list(repos))
        return [str(c.args[0]) for c in out.call_args_list]

    def names(self, where):
        return sorted(p.name for p in where.iterdir()) if where.exists() else []

    def test_a_model_is_fetched_once_and_one_in_cis_cache_not_at_all(self):
        self.repos["OpenMOSS-Team/MOVA-360p"] = {"video_dit/w.safetensors": 30, "model_index.json": 1, "README.md": 1}
        self.repos["Qwen/Qwen3-8B"] = {"model.safetensors": 40, "config.json": 1, "README.md": 1}
        self.in_ci("Qwen/Qwen3-8B", "model.safetensors", "config.json")  # CI never needed the README
        lines = self.run_fetch("OpenMOSS-Team/MOVA-360p", "Qwen/Qwen3-8B", "acme/gone", "../../x")
        self.assertEqual(self.downloads, ["OpenMOSS-Team/MOVA-360p"])
        self.assertEqual((self.f.USED / "models--OpenMOSS-Team--MOVA-360p").read_text(), "rev1\n")
        self.assertEqual((self.f.HUB / "models--OpenMOSS-Team--MOVA-360p" / "refs" / "main").read_text(), "rev1")
        self.assertRegex(lines[1], r"^model OpenMOSS-Team/MOVA-360p: fetched, 0\.0 GiB in \d+ s$")
        self.assertEqual(lines[2], "model Qwen/Qwen3-8B: in the node's CI cache")
        self.assertEqual(lines[3], "model acme/gone: not fetched: not an open model on the Hub (private and gated ones are not fetched)")
        self.assertEqual(lines[4], "model ../../x: not a Hub model id")
        self.assertEqual(self.run_fetch("OpenMOSS-Team/MOVA-360p"), ["model OpenMOSS-Team/MOVA-360p: fetched before"])
        self.assertEqual(self.downloads, ["OpenMOSS-Team/MOVA-360p"])

    def test_a_partial_copy_in_cis_cache_is_downloaded_whole(self):
        # A CI job cut off mid-download left the config: the probe would fail on the weights forever.
        self.repos["Qwen/Qwen3-8B"] = {"model.safetensors": 40, "config.json": 1}
        self.in_ci("Qwen/Qwen3-8B", "config.json")
        # CI's copy is whole, but offline lookups of main find an older revision
        self.repos["org/m"] = {"model.safetensors": 10}
        self.in_ci("org/m", "model.safetensors", main="rev0")
        self.run_fetch("Qwen/Qwen3-8B", "org/m")
        self.assertEqual(self.downloads, ["Qwen/Qwen3-8B", "org/m"])
        self.assertTrue((self.f.USED / "models--Qwen--Qwen3-8B").exists())

    def test_only_open_models_without_the_formats_sglang_never_loads(self):
        self.repos["amd/internal"] = {"model.safetensors": 1}
        self.private.add("amd/internal")
        self.repos["vendor/preview"] = {"model.safetensors": 1}  # shared early with whoever accepted
        self.gated.add("vendor/preview")
        self.repos["meta-llama/Llama-3.1-70B-Instruct"] = {"model.safetensors": 50, "original/consolidated.00.pth": 50}
        lines = self.run_fetch("amd/internal", "meta-llama/Llama-3.1-70B-Instruct", "vendor/preview")
        self.assertEqual(lines[-1], f"model vendor/preview: {NO}")
        self.assertEqual(lines[0], "model amd/internal: not fetched: not an open model on the Hub (private and gated ones are not fetched)")  # as if not there
        self.assertEqual(self.downloads, ["meta-llama/Llama-3.1-70B-Instruct"])  # 50 of 100 bytes: under the cap
        self.repos["org/listless"] = {}  # no file list: no size to check
        self.assertEqual(self.run_fetch("org/listless"),
                         ["model org/listless: not fetched: 0 files, or sizes the Hub does not give"])
        snapshot = self.f.HUB / "models--meta-llama--Llama-3.1-70B-Instruct" / "snapshots" / "rev1"
        self.assertEqual(self.names(snapshot), ["model.safetensors"])

    def test_room_is_made_from_the_least_recently_named_never_from_this_probes(self):
        self.cached("org/old", 30, days_ago=3)
        self.cached("org/older", 30, days_ago=5)
        self.cached("org/oldest", 30, days_ago=7)
        self.repos["org/new"] = {"model.safetensors": 50}
        self.run_fetch("org/oldest", "org/new")
        # 90 cached + 50 new > 100: org/older goes, then org/old; org/oldest is named by this probe
        self.assertEqual(self.names(self.f.HUB), ["models--org--new", "models--org--oldest"])
        self.assertEqual(self.names(self.f.USED), ["models--org--new", "models--org--oldest"])

    def test_a_model_unnamed_for_two_weeks_goes_even_when_nothing_is_downloaded(self):
        self.cached("org/stale", 10, days_ago=15)
        self.cached("org/fresh", 10, days_ago=1)
        self.assertEqual(self.run_fetch("org/fresh"), ["model org/fresh: fetched before"])
        self.assertEqual(self.names(self.f.HUB), ["models--org--fresh"])

    def test_room_on_the_disk_counts_too(self):
        self.cached("org/a", 30, days_ago=1)
        self.cached("org/b", 30, days_ago=2)
        self.repos["org/new"] = {"model.safetensors": 20}
        disk = SimpleNamespace(total=1000, free=110)  # 10 bytes over the 10% to keep free
        with mock.patch.object(self.f.shutil, "disk_usage", return_value=disk):
            self.run_fetch("org/a", "org/new")
        self.assertEqual(self.names(self.f.HUB), ["models--org--a", "models--org--new"])  # b made the room
        disk.free = 100
        self.repos["org/next"] = {"model.safetensors": 50}
        with mock.patch.object(self.f.shutil, "disk_usage", return_value=disk):
            lines = self.run_fetch("org/a", "org/new", "org/next")
        self.assertIn("model org/next: not fetched: 0.0 GiB does not fit (the probe cache may hold 0.0 GiB)", lines)
        self.assertEqual(self.names(self.f.HUB), ["models--org--a", "models--org--new"])  # nothing dropped for it

    def test_nothing_is_dropped_for_a_model_that_cannot_fit(self):
        self.repos["org/huge"] = {"model.safetensors": 61}
        self.cached("org/a", 30, days_ago=1)
        self.cached("org/b", 30, days_ago=2)
        self.cached("org/c", 20, days_ago=3)
        self.repos["org/new"] = {"model.safetensors": 50}
        lines = self.run_fetch("org/huge", "org/a", "org/b", "org/new")
        self.assertIn("model org/huge: not fetched: 0.0 GiB is over the 0.0 GiB a probe's model may have", lines)
        self.assertIn("model org/new: not fetched: 0.0 GiB does not fit (the probe cache may hold 0.0 GiB)", lines)
        self.assertEqual(self.downloads, [])
        self.assertIn("models--org--c", self.names(self.f.HUB))  # 60 named + 50 cannot fit in 100: c stays

    def test_an_unfinished_download_is_never_shown_and_resumes_until_it_expires(self):
        self.repos["org/big"] = {"model.safetensors": 40}
        with mock.patch.object(self.hub, "snapshot_download", side_effect=TimeoutError()):
            lines = self.run_fetch("org/big")
        self.assertEqual(lines[-1], "model org/big: not fetched after 0 s: TimeoutError: ")  # no message, no crash
        self.assertFalse((self.f.USED / "models--org--big").exists())
        partial = self.f.HUB / "models--org--big" / "blobs" / "b"  # a file the cut-off download had finished
        partial.parent.mkdir(parents=True)
        partial.write_bytes(b"x" * 20)
        self.repos["org/other"] = {"model.safetensors": 10}
        self.run_fetch("org/other")
        self.assertTrue(partial.exists())  # room enough: kept for the probe that names it again
        when = time.time() - 15 * 86400
        os.utime(self.f.HUB / "models--org--big", (when, when))
        self.repos["org/third"] = {"model.safetensors": 10}
        self.run_fetch("org/third")
        self.assertFalse((self.f.HUB / "models--org--big").exists())

    def test_a_download_that_did_not_bring_every_file_is_not_shown(self):
        self.repos["org/m"] = {"model.safetensors": 10, "config.json": 1}
        with mock.patch.object(self.hub, "snapshot_download",
                               side_effect=lambda *a, **k: self.snapshot_download(*a, **k, skip={"config.json"})):
            lines = self.run_fetch("org/m")
        self.assertEqual(lines[-1], "model org/m: not fetched: the download did not bring every file")
        self.assertFalse((self.f.USED / "models--org--m").exists())

    def test_a_model_follows_the_hubs_revision_and_gives_way_to_cis(self):
        self.cached("org/m", 10, days_ago=1)
        (self.f.USED / "models--org--m").write_text("rev0\n")  # fetched before the Hub moved on
        self.run_fetch("org/m")
        self.assertEqual(self.downloads, ["org/m"])
        self.assertEqual((self.f.USED / "models--org--m").read_text(), "rev1\n")
        with mock.patch.object(self, "model_info", side_effect=OSError("Temporary failure in name resolution")):
            lines = self.run_fetch("org/m")
        self.assertIn("model org/m: fetched before (the Hub could not be asked whether it changed: OSError", lines[0])
        self.in_ci("org/m", "model.safetensors")  # CI has the current revision now: ours would hide it
        self.assertEqual(self.run_fetch("org/m"), ["model org/m: in the node's CI cache"])
        self.assertFalse((self.f.HUB / "models--org--m").exists())

    def test_a_new_revision_that_cannot_fit_leaves_the_older_one_and_says_so(self):
        self.cached("org/m", 30, days_ago=1)
        (self.f.HUB / "models--org--m" / "snapshots" / "rev0").mkdir(parents=True)
        (self.f.USED / "models--org--m").write_text("rev0\n")
        self.cached("org/a", 40, days_ago=1)
        self.repos["org/m"] = {"model.safetensors": 61}  # over the 60 a model may have
        self.assertEqual(self.run_fetch("org/m", "org/a")[0], "model org/m: not fetched: 0.0 GiB is over the "
                         "0.0 GiB a probe's model may have; probes see its older revision rev0")
        self.repos["org/m"] = {"model.safetensors": 60}  # 40 named + 60 fits only with the old 30 gone
        self.run_fetch("org/m", "org/a")
        self.assertEqual(self.names(self.f.HUB / "models--org--m" / "snapshots"), ["rev1"])
        self.assertEqual((self.f.USED / "models--org--m").read_text(), "rev1\n")

    def test_another_revisions_files_never_count_as_room(self):
        # A repo pushing a new revision between probes must not grow its folder past the caps.
        old = self.f.HUB / "models--org--m" / "snapshots" / "rev0"
        old.mkdir(parents=True)
        (self.f.HUB / "models--org--m" / "blobs").mkdir()
        (self.f.HUB / "models--org--m" / "blobs" / "old").write_bytes(b"x" * 50)
        self.repos["org/m"] = {"model.safetensors": 40}
        self.run_fetch("org/m")
        self.assertEqual(self.names(self.f.HUB / "models--org--m" / "snapshots"), ["rev1"])
        self.assertFalse((self.f.HUB / "models--org--m" / "blobs" / "old").exists())

    def test_a_model_fetched_before_that_lacks_a_file_is_completed_and_hidden_until_then(self):
        # A file gone since, or one an older IGNORE left out: an offline load of it would fail on every probe.
        self.cached("org/m", 10, days_ago=1)
        self.repos["org/m"]["config.json"] = 1
        with mock.patch.object(self.hub, "snapshot_download", side_effect=TimeoutError()):
            self.assertEqual(self.run_fetch("org/m"), ["model org/m: fetching 0.0 GiB",
                                                       "model org/m: not fetched after 0 s: TimeoutError: "])
        self.assertFalse((self.f.USED / "models--org--m").exists())
        self.run_fetch("org/m")
        self.assertEqual(self.downloads, ["org/m"])
        self.assertTrue((self.f.HUB / "models--org--m" / "snapshots" / "rev1" / "config.json").exists())
        self.assertEqual(self.run_fetch("org/m"), ["model org/m: fetched before"])

    def test_what_a_killed_download_left_half_written_goes(self):
        half = self.f.HUB / "models--org--m" / "blobs" / "abc.1234abcd.incomplete"
        half.parent.mkdir(parents=True)
        half.write_bytes(b"x" * 20)
        self.repos["org/m"] = {"model.safetensors": 10}
        self.run_fetch("org/other")
        self.assertFalse(half.exists())

    def test_a_model_made_private_since_goes(self):
        self.cached("org/m", 10, days_ago=1)
        self.private.add("org/m")
        self.assertEqual(self.run_fetch("org/m"), ["model org/m: not fetched: not an open model on the Hub (private and gated ones are not fetched)"])
        self.assertEqual(self.names(self.f.HUB), [])

    def test_a_model_that_cannot_be_removed_frees_nothing(self):
        self.cached("org/old", 50, days_ago=2)
        self.repos["org/new"] = {"model.safetensors": 60}
        with mock.patch.object(self.f.shutil, "rmtree"):  # a file the job's user cannot delete
            lines = self.run_fetch("org/new")
        self.assertIn("model org/new: not fetched: 0.0 GiB does not fit (the probe cache may hold 0.0 GiB)", lines)
        self.assertEqual(self.downloads, [])

    def test_with_no_model_named_it_only_clears(self):
        self.cached("org/stale", 10, days_ago=15)
        half = self.f.HUB / "models--org--x" / "blobs" / "a.1234abcd.incomplete"
        half.parent.mkdir(parents=True)
        half.write_bytes(b"x")
        self.assertEqual(self.run_fetch(), [])
        self.assertEqual(self.names(self.f.HUB), ["models--org--x"])
        self.assertFalse(half.exists())

    def test_one_models_trouble_stops_no_other(self):
        self.repos["org/broken"] = {"model.safetensors": 10}
        self.repos["org/m"] = {"model.safetensors": 10}
        real = self.f.complete

        def complete(snapshot, files):  # the cache changing under one model's check
            if "broken" in str(snapshot):
                raise FileNotFoundError()
            return real(snapshot, files)

        with mock.patch.object(self.f, "complete", side_effect=complete):
            lines = self.run_fetch("org/broken", "org/m")
        self.assertIn("model org/broken: not fetched: FileNotFoundError: ", lines)  # no message, no crash
        self.assertTrue((self.f.USED / "models--org--m").exists())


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

    def test_the_fix_agent_has_a_clock_and_no_rule_lets_date_read_a_file(self):
        self.assertIn("Bash(date -u)", utils.AUTOFIX_TOOLS)  # when a closed window reopens, how much time is left
        # Claude Code's own read-only check refuses date -f (it reads a file); an allow rule skips that check.
        self.assertEqual([t for t in utils.AUTOFIX_TOOLS if re.search(r"\bdate\b", t)], ["Bash(date -u)"])


if __name__ == "__main__":
    unittest.main()
