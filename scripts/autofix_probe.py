#!/usr/bin/env python3
"""Run a probe script on an MI355X GPU on Crusoe, for the CI Autofix agent.

    gpu-probe .ci-context/probes/<name>.py [--with-changes] [--rocm rocm10] [--image rocm/sgl-dev:<tag>]

The script runs in /probe with the worktree's commit of sglang in /probe/src (``python/`` first on
PYTHONPATH; ``test/`` too, so ``python3 -m pytest /probe/src/test/...`` runs a test), plus the
worktree's uncommitted changes (new files included) with ``--with-changes``, in the node's own
rocm/sgl-dev image, on one GPU of crsuse2-m2m-v3-022, for at most 25 minutes, with no network.
Its output is printed and its exit code returned (2: it did not run).

The work is done by ``runner/crusoe-probe/gate.sh`` on crs-m2m-cpu-spur-arc-016, the only
command the key in ``$AUTOFIX_PROBE_KEY_FILE`` may run there. The gate refuses a probe that
would get in anyone's way (CI waiting, no free GPU, PR Test about to start); this client waits
and asks again, for up to ``WAIT_FOR_GPU_SECS``. A probe this client leaves unfinished, for any
reason, is cancelled.
"""

import argparse
import base64
import io
import os
import secrets
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

HOST = "crs-m2m-cpu-spur-arc-016.crusoe.amd.com"
USER = "z1_sglangci"
HOST_KEY = "AAAAC3NzaC1lZDI1NTE5AAAAIEehnoXPfipe+7JbLLqNz/3IaVgCPkE2YBEhVgl3MDxz"  # ssh-ed25519
WAIT_FOR_GPU_SECS = 25 * 60
POLL_SECS = 20
RUN_TIMEOUT_SECS = 40 * 60  # Spur's start-up (about 90 s) + the 30-minute job limit + slack
GATE_TIMEOUT_SECS = 900     # a first submit clones sglang
MAX_SCRIPT_BYTES = 200_000
PROBES_DIR = ".ci-context/probes"  # outside the fix: staged_patch() leaves .ci-context out


def gate(command: str, stdin: bytes = b"") -> str:
    """Run one gate command on arc-016; its stdout (and stderr)."""
    import paramiko

    client = paramiko.SSHClient()
    client.get_host_keys().add(HOST, "ssh-ed25519", paramiko.Ed25519Key(data=base64.b64decode(HOST_KEY)))
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    client.connect(HOST, username=USER, key_filename=os.environ["AUTOFIX_PROBE_KEY_FILE"],
                   look_for_keys=False, allow_agent=False, timeout=30)
    try:
        chan_in, out, err = client.exec_command(command, timeout=GATE_TIMEOUT_SECS)
        if stdin:
            chan_in.write(stdin)
        chan_in.channel.shutdown_write()
        return out.read().decode("utf-8", "replace") + err.read().decode("utf-8", "replace")
    finally:
        client.close()


def ask(command: str, tries: int = 3) -> str:
    """``gate()``, asked again after a connection error."""
    for i in range(tries):
        try:
            return gate(command)
        except Exception as exc:  # network, SSH, timeout
            if i == tries - 1:
                raise
            print(f"gpu-probe: {command.split()[0]} failed ({exc}); trying again", flush=True)
            time.sleep(POLL_SECS)
    return ""


def worktree_patch(worktree: Path) -> bytes:
    """The worktree's uncommitted change as a binary patch, new files included, .ci-context left out.
    Staged in a separate index, so the worktree's own index is not touched."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        subprocess.run(["git", "read-tree", "HEAD"], cwd=worktree, env=env, check=True, capture_output=True)
        subprocess.run(["git", "add", "-A", "--", ".", ":(exclude).ci-context"], cwd=worktree, env=env,
                       check=True, capture_output=True)
        return subprocess.run(["git", "diff", "--cached", "--binary", "HEAD"], cwd=worktree, env=env,
                              check=True, capture_output=True).stdout


def bundle(script: Path, worktree: Path, with_changes: bool) -> bytes:
    """tar.gz with probe.py and, with *with_changes*, the worktree's change as patch.diff."""
    data = script.read_bytes()
    if len(data) > MAX_SCRIPT_BYTES:
        sys.exit(f"gpu-probe: {script} is over {MAX_SCRIPT_BYTES} bytes")
    files = {"probe.py": data}
    if with_changes:
        files["patch.diff"] = worktree_patch(worktree)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def submit(probe_id: str, sha: str, rocm: str, image: str, payload: bytes) -> bool | None:
    """True: submitted; False: refused; None: unknown (the gate may have submitted it)."""
    deadline = time.time() + WAIT_FOR_GPU_SECS
    while True:
        try:
            answer = gate(f"submit {probe_id} {sha} {rocm} {image}", payload).strip()
        except Exception as exc:
            print(f"gpu-probe: not run: submit failed ({exc})")
            return None
        if answer.startswith("SUBMITTED"):
            return True
        if answer.startswith("REFUSED") and "probes are used" not in answer and time.time() < deadline:
            print(f"gpu-probe: {answer}; asking again in 2 minutes", flush=True)
            time.sleep(120)
            continue
        print(f"gpu-probe: not run: {answer}")
        return False


def run(script: Path, worktree: Path, with_changes: bool, rocm: str, image: str) -> int:
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=worktree, capture_output=True, text=True,
                         check=True).stdout.strip()
    payload = bundle(script, worktree, with_changes)
    probe_id = f"p{int(time.time())}-{secrets.token_hex(3)}"
    submitted = submit(probe_id, sha, rocm, image, payload)
    finished = submitted is False  # refused: nothing to cancel
    try:
        if not submitted:
            return 2
        print(f"gpu-probe: submitted {probe_id} at sglang {sha[:12]}"
              f"{' with the worktree changes' if with_changes else ''} ({rocm}, {image}); waiting for it",
              flush=True)
        end = time.time() + RUN_TIMEOUT_SECS
        status = ""
        while time.time() < end:
            time.sleep(POLL_SECS)
            status = ask(f"status {probe_id}").strip()
            if status.startswith(("DONE", "GONE")):
                break
        else:
            print(f"gpu-probe: no result after {RUN_TIMEOUT_SECS // 60} minutes")
            return 2
        print(ask(f"fetch {probe_id}"))
        finished = True
        code = status.removeprefix("DONE").strip()
        return int(code) if code.isdigit() else 2
    finally:
        if not finished:
            try:
                gate(f"cancel {probe_id}")
            except Exception:
                pass


def main() -> int:
    ap = argparse.ArgumentParser(prog="gpu-probe", description=__doc__.split("\n\n")[0])
    ap.add_argument("script", type=Path)
    ap.add_argument("--with-changes", action="store_true",
                    help="apply the worktree's uncommitted change to the sglang source first")
    ap.add_argument("--rocm", default="rocm10", choices=["rocm10", "rocm720", "rocm724"])
    ap.add_argument("--image", default="auto", help="rocm/sgl-dev:<tag> on the node; default the newest of --rocm")
    args = ap.parse_args()
    if not os.environ.get("AUTOFIX_PROBE_KEY_FILE"):
        print("gpu-probe: no GPU access here (AUTOFIX_PROBE_KEY_FILE is not set)")
        return 2
    worktree = Path.cwd()
    script = args.script.resolve()
    if script.is_relative_to(worktree.resolve()) and not script.is_relative_to((worktree / ".ci-context").resolve()):
        print(f"gpu-probe: write the probe under {PROBES_DIR}/, not in the worktree: it would become part of your fix")
        return 2
    # Killed by the caller (a tool timeout): run()'s finally cancels the probe.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(2))
    return run(script, worktree, args.with_changes, args.rocm, args.image)


if __name__ == "__main__":
    sys.exit(main())
