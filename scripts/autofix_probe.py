#!/usr/bin/env python3
"""Run a probe script on an MI355X GPU on Crusoe, for the CI Autofix agent.

    gpu-probe <script.py> [--with-changes] [--rocm rocm10] [--image rocm/sgl-dev:<tag>]

The script runs in /probe with the worktree's commit of sglang in /probe/src (``python/`` first on
PYTHONPATH; ``test/`` too, so ``python3 -m pytest /probe/src/test/...`` runs a test), plus the
worktree's uncommitted changes with ``--with-changes``, in the node's own rocm/sgl-dev image, on
one GPU of crsuse2-m2m-v3-022, for at most 25 minutes, with no network. Its output is printed.

The work is done by ``runner/crusoe-probe/gate.sh`` on crs-m2m-cpu-spur-arc-016, the only
command the key in ``$AUTOFIX_PROBE_KEY_FILE`` may run there. The gate refuses a probe that
would get in anyone's way (CI waiting, no free GPU, PR Test about to start); this client waits
and asks again, for up to ``WAIT_FOR_GPU_SECS``.
"""

import argparse
import io
import os
import secrets
import subprocess
import sys
import tarfile
import time
from pathlib import Path

HOST = "crs-m2m-cpu-spur-arc-016.crusoe.amd.com"
USER = "z1_sglangci"
HOST_KEY = "AAAAC3NzaC1lZDI1NTE5AAAAIEehnoXPfipe+7JbLLqNz/3IaVgCPkE2YBEhVgl3MDxz"  # ssh-ed25519
WAIT_FOR_GPU_SECS = 30 * 60
POLL_SECS = 20
RUN_TIMEOUT_SECS = 50 * 60  # Spur's start-up (about 90 s) + the 30-minute job limit + slack
MAX_SCRIPT_BYTES = 200_000


def gate(command: str, stdin: bytes = b"") -> str:
    """Run one gate command on arc-016; its stdout."""
    import base64

    import paramiko

    client = paramiko.SSHClient()
    client.get_host_keys().add(HOST, "ssh-ed25519", paramiko.Ed25519Key(data=base64.b64decode(HOST_KEY)))
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    client.connect(HOST, username=USER, key_filename=os.environ["AUTOFIX_PROBE_KEY_FILE"],
                   look_for_keys=False, allow_agent=False, timeout=30)
    try:
        chan_in, out, err = client.exec_command(command, timeout=600)
        if stdin:
            chan_in.write(stdin)
        chan_in.channel.shutdown_write()
        text = out.read().decode("utf-8", "replace")
        return text + err.read().decode("utf-8", "replace")
    finally:
        client.close()


def bundle(script: Path, worktree: Path, with_changes: bool) -> bytes:
    """tar.gz with probe.py and, with *with_changes*, the worktree's uncommitted diff as patch.diff."""
    data = script.read_bytes()
    if len(data) > MAX_SCRIPT_BYTES:
        sys.exit(f"gpu-probe: {script} is over {MAX_SCRIPT_BYTES} bytes")
    files = {"probe.py": data}
    if with_changes:
        files["patch.diff"] = subprocess.run(["git", "diff", "--binary", "HEAD"], cwd=worktree,
                                             capture_output=True, check=True).stdout
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def run(script: Path, worktree: Path, with_changes: bool, rocm: str, image: str) -> int:
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=worktree, capture_output=True, text=True,
                         check=True).stdout.strip()
    payload = bundle(script, worktree, with_changes)
    probe_id = f"p{int(time.time())}-{secrets.token_hex(3)}"
    deadline = time.time() + WAIT_FOR_GPU_SECS
    while True:
        answer = gate(f"submit {probe_id} {sha} {rocm} {image}", payload).strip()
        if answer.startswith("SUBMITTED"):
            break
        if answer.startswith("REFUSED") and "probes are used" not in answer and time.time() < deadline:
            print(f"gpu-probe: {answer}; asking again in 2 minutes", flush=True)
            time.sleep(120)
            continue
        print(f"gpu-probe: not run: {answer}")
        return 2
    print(f"gpu-probe: submitted {probe_id} at sglang {sha[:12]}"
          f"{' with the worktree changes' if with_changes else ''} ({rocm}, {image})", flush=True)
    end = time.time() + RUN_TIMEOUT_SECS
    status = ""
    while time.time() < end:
        time.sleep(POLL_SECS)
        status = gate(f"status {probe_id}").strip()
        if status.startswith(("DONE", "GONE")):
            break
    else:
        gate(f"cancel {probe_id}")
        print(f"gpu-probe: no result after {RUN_TIMEOUT_SECS // 60} minutes; cancelled")
        return 2
    print(gate(f"fetch {probe_id}"))
    code = status.removeprefix("DONE").strip()
    return int(code) if code.isdigit() else 2


def main() -> int:
    ap = argparse.ArgumentParser(prog="gpu-probe", description=__doc__.split("\n\n")[0])
    ap.add_argument("script", type=Path)
    ap.add_argument("--with-changes", action="store_true",
                    help="apply the worktree's uncommitted changes to the sglang source first")
    ap.add_argument("--rocm", default="rocm10", choices=["rocm10", "rocm720", "rocm724"])
    ap.add_argument("--image", default="auto", help="rocm/sgl-dev:<tag> on the node; default the newest of --rocm")
    args = ap.parse_args()
    if not os.environ.get("AUTOFIX_PROBE_KEY_FILE"):
        print("gpu-probe: no GPU access here (AUTOFIX_PROBE_KEY_FILE is not set)")
        return 2
    return run(args.script.resolve(), Path.cwd(), args.with_changes, args.rocm, args.image)


if __name__ == "__main__":
    sys.exit(main())
