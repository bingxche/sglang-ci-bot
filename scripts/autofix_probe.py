#!/usr/bin/env python3
"""Run a probe script on an MI355X GPU on Crusoe, for the CI Autofix agent.

    gpu-probe .ci-context/probes/<name>.py [--with-changes] [--rocm rocm10] [--image rocm/sgl-dev:<tag>]
              [--model <org>/<name> ...]

The script runs in /probe with the worktree's commit of sglang in /probe/src (``python/`` first on
PYTHONPATH; ``test/`` too, so ``python3 -m pytest /probe/src/test/...`` runs a test), plus the
worktree's uncommitted changes (new files included) with ``--with-changes``, in the node's own
rocm/sgl-dev image, on one GPU of crsuse2-m2m-v3-022, for at most 25 minutes, with no network.
It reads offline the models the node's CI jobs downloaded and those the gate downloaded for probes:
first the Hub models ``--model`` and ``$AUTOFIX_PROBE_MODELS`` (the failing logs', ``probe_models()``)
name, at most ``MAX_MODELS``. Its output is printed, and saved as
``.ci-context/probes/<name>-<id>.out``, and its exit code returned (2: it did not run).

The work is done by ``runner/crusoe-probe/gate.sh`` on crs-m2m-cpu-spur-arc-016, the only
command the key in ``$AUTOFIX_PROBE_KEY_FILE`` may run there. The gate refuses a probe that
would get in anyone's way (CI waiting, no free GPU, PR Test about to start); this client waits
and asks again, for up to ``WAIT_FOR_GPU_SECS``. A probe this client leaves unfinished, for any
reason, is cancelled. With ``$AUTOFIX_DEADLINE`` (when the fix agent is stopped, in epoch seconds), it
sends no probe that could not run before the agent's last ``REPORT_SECS``, polls none into them, and says
at once when the gate's closed window outlasts that.
"""

import argparse
import base64
import hashlib
import io
import os
import re
import secrets
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timedelta, timezone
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
# gate.sh's in_ci_window(): PR Test (AMD)'s scheduled starts (UTC minute of the day, and the ISO
# weekdays, or every day), around which the gate refuses every probe, from CLOSED_BEFORE minutes
# before a start to CLOSED_AFTER minutes after it.
CI_STARTS = ((60, None), (780, None), (240, (6, 7)))
CLOSED_BEFORE, CLOSED_AFTER = 35, 60
REPORT_SECS = 15 * 60  # left to the fix agent after gpu-probe gives up, to write its report
MIN_RUN_SECS = 5 * 60  # a probe sent later than this before then is cancelled before it has run
MAX_MODELS = 8  # Hub models one probe may name: gate.sh refuses more
# A Hub model id, as gate.sh and runner/crusoe-probe/fetch.py take it ("--" and ".." not in it).
MODEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,94}[A-Za-z0-9])?/[A-Za-z0-9](?:[A-Za-z0-9._-]{0,94}[A-Za-z0-9])?")
# Where a test's log names a model it loads: a server's command line, sglang's server_args, a Hub URL
# or error, AMD CI's check of the cache for a model (check_hf_cache_space.sh); and, looked for on its
# own as it can be a command line's value, a path into a model's folder in the Hub cache (not a
# listing of the cache's folders, which names every model in it).
_MODEL_REFS = re.compile(  # each part bounded, as a log anyone can write must not make it crawl
    r"--(?:model-path|model|tokenizer-path|speculative-draft-model-path)[= ]['\"]?(?P<arg>[^\s'\"]{1,200})"
    r"|\b(?:model_path|tokenizer_path|speculative_draft_model_path)['\"]?\s*[:=]\s*['\"](?P<kw>[^'\"]{1,200})"
    r"|(?<![\w.-])huggingface\.co/(?:api/models/)?(?P<url>[\w.-]{1,96}/[\w.-]{1,96})"
    r"|\bModel (?P<err>[\w.-]{1,96}/[\w.-]{1,96}) not found"
    r"|(?<![\w.-])(?P<chk>[\w.-]{1,96}/[\w.-]{1,96}) is (?:already cached at|NOT cached)")
_CACHE_PATHS = re.compile(r"/models--((?:(?!--)[\w.-]){1,96})--((?:(?!--)[\w.-]){1,96})/(?:snapshots|blobs|refs)/")
_NOT_ORGS = {"api", "datasets", "spaces", "docs", "blog", "models", "organizations", "settings", "papers", "collections",
             "learn", "posts", "tasks", "chat", "enterprise", "repos"}  # huggingface.co pages that are no model


def is_model(text: str) -> bool:
    return bool(MODEL_RE.fullmatch(text)) and "--" not in text and ".." not in text


def probe_models(texts) -> list[str]:
    """The Hub models the failing tests' logs (*texts*) show them loading, first named first, at most
    ``MAX_MODELS``; the gate downloads them for every probe of the attempt."""
    found = []
    for text in texts:
        refs = [(m.start(), m["arg"] or m["kw"] or m["url"] or m["err"] or m["chk"]) for m in _MODEL_REFS.finditer(text)]
        refs += [(m.start(), f"{m[1]}/{m[2]}") for m in _CACHE_PATHS.finditer(text)]
        for _, ref in sorted(refs):
            ref = ref.rstrip(".,;:)]}")
            if is_model(ref) and ref.split("/")[0] not in _NOT_ORGS and ref not in found:
                found.append(ref)
    return found[:MAX_MODELS]


def closed_windows(start: float, end: float) -> list[tuple[float, float]]:
    """The times (epoch seconds) between *start* and *end* in which the gate refuses every probe."""
    windows = []
    day = datetime.fromtimestamp(start, timezone.utc).date() - timedelta(days=1)
    while day <= datetime.fromtimestamp(end, timezone.utc).date() + timedelta(days=1):
        midnight = datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp()
        for minute, weekdays in CI_STARTS:
            opens, closes = midnight + (minute - CLOSED_BEFORE) * 60, midnight + (minute + CLOSED_AFTER) * 60
            if (weekdays is None or day.isoweekday() in weekdays) and opens < end and closes > start:
                windows.append((opens, closes))
        day += timedelta(days=1)
    return sorted(windows)


def utc(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%H:%M UTC")


def stop_time() -> float:
    """When gpu-probe stops waiting: ``REPORT_SECS`` before ``$AUTOFIX_DEADLINE``, or never."""
    deadline = os.environ.get("AUTOFIX_DEADLINE", "")
    return int(deadline) - REPORT_SECS if deadline.isdigit() else float("inf")


def clock(stop: float) -> str:
    stopped = f"; you are stopped at {utc(stop + REPORT_SECS)}" if stop < float("inf") else ""
    return f"it is {utc(time.time())}{stopped}"


def gate(command: str, stdin: bytes = b"") -> str:
    """Run one gate command on arc-016; its stdout (and stderr)."""
    import paramiko

    client = paramiko.SSHClient()
    client.get_host_keys().add(HOST, "ssh-ed25519", paramiko.Ed25519Key(data=base64.b64decode(HOST_KEY)))
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    client.connect(HOST, username=USER, key_filename=os.environ["AUTOFIX_PROBE_KEY_FILE"],
                   look_for_keys=False, allow_agent=False, timeout=30)
    try:
        left = stop_time() - time.time()  # a hung call must not eat the fix agent's time to report
        chan_in, out, err = client.exec_command(command, timeout=min(GATE_TIMEOUT_SECS, max(60, left)))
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
            if i == tries - 1 or time.time() >= stop_time():
                raise
            print(f"gpu-probe: {command.split()[0]} failed ({exc}); trying again", flush=True)
            time.sleep(POLL_SECS)
    return ""


def worktree_patch(worktree: Path, base_env: dict | None = None) -> bytes:
    """The worktree's uncommitted change as a binary patch, new files included, .ci-context left out.
    Staged in a separate index, so the worktree's own index is not touched."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {**(os.environ if base_env is None else base_env), "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        for args in (["read-tree", "HEAD"], ["add", "-A", "--", ".", ":(exclude).ci-context"]):
            subprocess.run(["git", *args], cwd=worktree, env=env, check=True, capture_output=True, timeout=300)
        return subprocess.run(["git", "diff", "--cached", "--binary", "HEAD"], cwd=worktree, env=env,
                              check=True, capture_output=True, timeout=300).stdout


def applied_part(patch: bytes) -> tuple[bytes, list[str]]:
    """The part of *patch* the gate applies (gate.sh's ``git apply --include``: python/ and test/), and
    the files it leaves out."""
    kept, left_out = b"", []
    for section in re.split(rb"(?m)^(?=diff --git )", patch):
        path = re.match(rb"diff --git a/(\S+)", section)
        if path and path.group(1).startswith((b"python/", b"test/")):
            kept += section
        elif path:
            left_out.append(path.group(1).decode(errors="replace"))
    return kept, left_out


def bundle(script: Path, worktree: Path, with_changes: bool, models: list[str] = ()) -> bytes:
    """tar.gz with probe.py, with *with_changes* the worktree's change as patch.diff, and the Hub
    models to download first as models.txt."""
    data = script.read_bytes()
    if len(data) > MAX_SCRIPT_BYTES:
        sys.exit(f"gpu-probe: {script} is over {MAX_SCRIPT_BYTES} bytes")
    files = {"probe.py": data}
    if with_changes:
        files["patch.diff"] = worktree_patch(worktree)
    if models:
        files["models.txt"] = "".join(f"{m}\n" for m in models).encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def submit(probe_id: str, sha: str, rocm: str, image: str, payload: bytes,
           stop: float = float("inf")) -> bool | None:
    """True: submitted; False: refused; None: unknown (the gate may have submitted it)."""
    last = stop - MIN_RUN_SECS
    deadline = min(time.time() + WAIT_FOR_GPU_SECS, last)
    while True:
        if time.time() > last:  # bundling the change took that long
            print(f"gpu-probe: not run: it sends no probe after {utc(last)}; {clock(stop)}")
            return False
        try:
            answer = gate(f"submit {probe_id} {sha} {rocm} {image}", payload).strip()
        except Exception as exc:
            print(f"gpu-probe: not run: submit failed ({exc}); {clock(stop)}")
            return None
        if answer.startswith("SUBMITTED"):
            return True
        now = time.time()
        # In a closed window the gate refuses every probe, whichever reason it gives first.
        reopens = max((b for _, b in closed_windows(now, now + 1)), default=now)
        retry = answer.startswith("REFUSED") and "probes are used" not in answer
        if retry and reopens <= last and now + 120 <= deadline:
            print(f"gpu-probe: {answer}; asking again in 2 minutes", flush=True)
            time.sleep(120)
            continue
        closed = f"; probes are closed until {utc(reopens)}" if retry and reopens > now else ""
        print(f"gpu-probe: not run: {answer}{closed}; {clock(stop)}")
        return False


def run(script: Path, worktree: Path, with_changes: bool, rocm: str, image: str, models: list[str] = ()) -> int:
    stop = stop_time()
    if time.time() > stop - MIN_RUN_SECS:
        print(f"gpu-probe: not run: it sends no probe after {utc(stop - MIN_RUN_SECS)}; {clock(stop)}")
        return 2
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=worktree, capture_output=True, text=True,
                         check=True).stdout.strip()
    payload = bundle(script, worktree, with_changes, models)
    patch = ""
    if with_changes:
        with tarfile.open(fileobj=io.BytesIO(payload)) as tar:
            applied, left_out = applied_part(tar.extractfile("patch.diff").read())
        patch = f" (patch {hashlib.sha256(applied).hexdigest()[:12]})"  # which version of the change it ran
        if left_out:
            print(f"gpu-probe: the gate applies only python/ and test/; not in this probe: {', '.join(left_out[:5])}"
                  + (f" and {len(left_out) - 5} more" if len(left_out) > 5 else ""), flush=True)
    probe_id = f"p{int(time.time())}-{secrets.token_hex(3)}"
    submitted = submit(probe_id, sha, rocm, image, payload, stop)
    finished = submitted is False  # refused: nothing to cancel
    try:
        if not submitted:
            return 2
        print(f"gpu-probe: submitted {probe_id} at sglang {sha[:12]}"
              f"{' with the worktree changes' if with_changes else ''} ({rocm}, {image})"
              f"{', downloading ' + ', '.join(models) + ' first if the node lacks them' if models else ''}; "
              "waiting for it", flush=True)
        end = min(time.time() + RUN_TIMEOUT_SECS, stop)
        status = ""
        while time.time() < end:
            time.sleep(min(POLL_SECS, max(0, end - time.time())))
            status = ask(f"status {probe_id}").strip()
            if status.startswith(("DONE", "GONE")):
                break
        else:
            print(f"gpu-probe: cancelled: no result by {utc(stop)}; {clock(stop)}" if end == stop
                  else f"gpu-probe: no result after {RUN_TIMEOUT_SECS // 60} minutes; {clock(stop)}")
            return 2
        output = ask(f"fetch {probe_id}")
        print(f"{output}\ngpu-probe: {status}; {clock(stop)}")
        finished = True
        if (worktree / ".ci-context").is_dir():  # not once the attempt has removed its worktree
            used = next((line.split(", image ", 1)[1] for line in output.splitlines()  # job.sh's first line
                         if line.startswith("PROBE: ") and ", image " in line), f"{image} (requested)")
            try:  # a new file, never through a link: the folder is the agent's
                (worktree / PROBES_DIR).mkdir(exist_ok=True)
                fd = os.open(worktree / PROBES_DIR / f"{script.stem[:80]}-{probe_id}.out",
                             os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
                with os.fdopen(fd, "wb") as f:
                    f.write(f"gpu-probe {script.name}{' --with-changes' + patch if with_changes else ''} --rocm {rocm} "
                            f"--image {used} at sglang {sha[:12]}: {status}"
                            f"{' (models: ' + ', '.join(models) + ')' if models else ''}\n{output}\n".encode())
            except OSError as exc:
                print(f"gpu-probe: output not saved ({exc})")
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
    ap.add_argument("--model", action="append", default=[], metavar="ORG/NAME",
                    help="a Hub model the probe loads that the node may not have: downloaded before the script runs")
    args = ap.parse_args()
    if not os.environ.get("AUTOFIX_PROBE_KEY_FILE"):
        print(f"gpu-probe: no GPU access here (AUTOFIX_PROBE_KEY_FILE is not set); {clock(stop_time())}")
        return 2
    bad = [m for m in args.model if not is_model(m)]
    if bad or len(set(args.model)) > MAX_MODELS:
        print(f"gpu-probe: not run: --model takes up to {MAX_MODELS} Hub models as <org>/<name>"
              + (f", not {', '.join(bad)}" if bad else "") + f"; {clock(stop_time())}")
        return 2
    found = [m for m in os.environ.get("AUTOFIX_PROBE_MODELS", "").split() if is_model(m)]
    models = list(dict.fromkeys(args.model + found))[:MAX_MODELS]
    # The top of the worktree, wherever the agent runs it from: what --with-changes sends, where outputs go.
    worktree = Path(subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=Path.cwd(), capture_output=True,
                                   text=True, check=True).stdout.strip())
    script = (args.script if args.script.exists() else worktree / args.script).resolve()
    if script.is_relative_to(worktree.resolve()) and not script.is_relative_to((worktree / ".ci-context").resolve()):
        print(f"gpu-probe: write the probe under {PROBES_DIR}/, not in the worktree: it would become part of your fix")
        return 2
    # Killed by the caller (a tool timeout): run()'s finally cancels the probe.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(2))
    return run(script, worktree, args.with_changes, args.rocm, args.image, models)


if __name__ == "__main__":
    sys.exit(main())
