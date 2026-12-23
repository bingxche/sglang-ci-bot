#!/usr/bin/env python3
"""Download the Hub models a CI-autofix GPU probe names, before its script runs (job.sh).

    python3 -I - ORG/NAME... < fetch.py

Runs in the node's rocm/sgl-dev image as the job's user, with network (when a model is named) but no
Hub token, and nothing of the agent's: the probe's script then reads the models read-only and
offline. /models is the probes' own model cache (CI's is only read, at /ci-hub):

- /models/hub is a Hub cache, each model's files in its own folder (the Hub's cache-wide blob store
  is turned off), so dropping the folder frees them. A model is shown to probes only once
  /models/used/models--ORG--NAME exists: it is written when every file the download was to bring is
  there, and touched whenever a probe names the model and they still are.
- Only open models, neither private nor gated (one closed since goes), so no token is needed and
  nothing shared with a token's owner can reach a probe. At the Hub's current revision (the one
  whose size was checked), without the copies of the weights sglang never loads (IGNORE). A model CI's cache holds whole at that revision is not downloaded,
  and a copy of ours that would hide it goes. When the Hub cannot be asked, a model fetched before
  is used as it is.
- The cache keeps at most MAX_TOTAL_BYTES, and one model at most MAX_MODEL_BYTES, and leaves the
  node's disk KEEP_FREE free. Any model untouched for EXPIRE_DAYS goes (an unfinished download
  counts from when it began); to make room, the models probes named least recently go, never one
  this probe names, and none when the room cannot be made.

One line per model says what happened. A download cut off (job.sh's time limit) resumes next time
from the files it finished; what it left half-written goes first.
"""

import fnmatch
import os
import re
import shutil
import sys
import time
from pathlib import Path

MODELS = Path("/models")
HUB, USED = MODELS / "hub", MODELS / "used"
CI_HUB = Path("/ci-hub")
MAX_MODEL_BYTES = 160 << 30
MAX_TOTAL_BYTES = 500 << 30
MAX_FILES = 2000
EXPIRE_DAYS = 14
KEEP_FREE = 0.10  # of the disk
# Copies of the weights no loader of sglang's asks for: Meta's original/ (only in LLM repos, whose loader
# asks for safetensors), and what multimodal_gen's loader leaves out itself. An offline load that asks
# for a file left out fails as an incomplete snapshot, so nothing else is.
IGNORE = ["original/*", "*.onnx", "*.msgpack"]
DOCS = ["*.md", "LICENSE*", "NOTICE*", ".gitattributes", "*.png", "*.jpg", "*.jpeg", "*.gif", "*.webp", "*.pdf"]
# A Hub repo id, as gate.sh and autofix_probe.py check it ("--" and ".." are not allowed in one).
MODEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,94}[A-Za-z0-9])?/[A-Za-z0-9](?:[A-Za-z0-9._-]{0,94}[A-Za-z0-9])?")


NOT_OPEN = "not fetched: not an open model on the Hub (private and gated ones are not fetched)"


def valid(repo: str) -> bool:
    return bool(MODEL_RE.fullmatch(repo)) and "--" not in repo and ".." not in repo


def folder(repo: str) -> str:
    return "models--" + repo.replace("/", "--")


def gib(n: int) -> str:
    return f"{n / (1 << 30):.1f} GiB"


def why(exc: Exception) -> str:
    return f"{type(exc).__name__}: {(str(exc).splitlines() or [''])[0][:200]}"


def size(path: Path) -> int:
    """Bytes of the files under *path* (the blobs; the snapshots' links count nothing)."""
    total = 0
    for root, _, files in os.walk(path):
        total += sum(os.lstat(os.path.join(root, f)).st_size for f in files
                     if not os.path.islink(os.path.join(root, f)))
    return total


def complete(snapshot: Path, files) -> bool:
    return snapshot.is_dir() and all((snapshot / f).exists() for f in files)


def in_ci_cache(name: str, sha: str, files) -> bool:
    """CI's cache holds the model whole (docs aside) at *sha*, and offline lookups find that revision."""
    ref = CI_HUB / name / "refs" / "main"
    if not ref.is_file():
        return False
    with ref.open("rb") as f:  # CI's containers can write CI's cache: read no more than a revision
        if f.read(100).strip() != sha.encode():
            return False
    return complete(CI_HUB / name / "snapshots" / sha, [f for f in files if not any(fnmatch.fnmatch(f, p) for p in DOCS)])


def drop(name: str) -> bool:
    """Remove a model from the cache; whether it is gone."""
    (USED / name).unlink(missing_ok=True)  # first: a model without it is never shown to a probe
    shutil.rmtree(HUB / name, ignore_errors=True)
    return not (HUB / name).exists()


def last_used(d: Path) -> float:
    marker = USED / d.name
    return (marker if marker.exists() else d).stat().st_mtime  # an unfinished download: when it began


def expire(keep: set[str], now: float) -> None:
    for d in HUB.glob("models--*"):
        if d.name not in keep and last_used(d) < now - EXPIRE_DAYS * 86400:
            drop(d.name)


def make_room(need: int, keep: set[str], room_on_disk: int) -> bool:
    """Drop the models probes named least recently, never one in *keep*, until *need* more bytes fit
    in the cache and in the *room_on_disk* bytes the disk can take; drop none when they cannot."""
    models = sorted((last_used(d), d.name, size(d)) for d in HUB.glob("models--*"))
    must_free = max(sum(n for *_, n in models) + need - MAX_TOTAL_BYTES, need - room_on_disk, 0)
    if must_free > sum(n for _, name, n in models if name not in keep):
        return False
    for _, name, nbytes in models:
        if must_free <= 0:
            break
        if name not in keep and drop(name):
            must_free -= nbytes
    return must_free <= 0


def fetch(repo: str, keep: set[str]) -> str:
    name = folder(repo)
    ours = (USED / name).exists() and (HUB / name).is_dir()
    from huggingface_hub import HfApi, snapshot_download

    try:
        info = HfApi().model_info(repo, files_metadata=True, timeout=30)  # huggingface_hub sets none
    except Exception as exc:  # not on the Hub, the Hub unreachable
        if type(exc).__name__ == "RepositoryNotFoundError":  # gone, or private since: no probe sees it any more
            drop(name)
            return NOT_OPEN
        if ours:
            os.utime(USED / name)
            return f"fetched before (the Hub could not be asked whether it changed: {why(exc)})"
        return f"not fetched: {why(exc)}"
    if info.private or info.gated:
        drop(name)
        return NOT_OPEN
    files = {s.rfilename: s.size for s in info.siblings or []
             if not any(fnmatch.fnmatch(s.rfilename, p) for p in IGNORE)}
    if in_ci_cache(name, info.sha, files):
        drop(name)  # a copy of ours, of an older revision, would hide CI's
        return "in the node's CI cache"
    old = (USED / name).read_text().strip() if ours else ""
    if old == info.sha:
        if complete(HUB / name / "snapshots" / info.sha, files):
            os.utime(USED / name)
            return "fetched before"
        (USED / name).unlink()  # a file gone since, or left out by an older IGNORE: shown again once whole
        old = ""
    stays = f"; probes see its older revision {old[:12]}" if old else ""
    if not files or len(files) > MAX_FILES or None in files.values():
        return f"not fetched: {len(files)} files, or sizes the Hub does not give{stays}"
    need = sum(files.values())
    if need > MAX_MODEL_BYTES:
        return f"not fetched: {gib(need)} is over the {gib(MAX_MODEL_BYTES)} a probe's model may have{stays}"
    # Another revision's files must not count as this one's: that folder goes, if the room can be made.
    other = any(s.name != info.sha for s in (HUB / name / "snapshots").glob("*"))
    have = 0 if other else size(HUB / name) if (HUB / name).exists() else 0
    disk = shutil.disk_usage(MODELS)
    if not make_room(need - have, keep - {name} if other else keep, int(disk.free - disk.total * KEEP_FREE)):
        return f"not fetched: {gib(need)} does not fit (the probe cache may hold {gib(MAX_TOTAL_BYTES)}){stays}"
    if other and not drop(name):
        return f"not fetched: its older revision could not be removed{stays}"
    print(f"model {repo}: fetching {gib(need)}", flush=True)
    start = time.time()
    try:  # the revision whose size was checked: its files, not what main points at by now
        path = Path(snapshot_download(repo, revision=info.sha, cache_dir=str(HUB), ignore_patterns=IGNORE,
                                      max_workers=8))
    except Exception as exc:
        return f"not fetched after {time.time() - start:.0f} s: {why(exc)}"
    if path.name != info.sha or not complete(path, files):
        return "not fetched: the download did not bring every file"
    (HUB / name / "refs").mkdir(parents=True, exist_ok=True)  # a pinned revision writes no refs/main
    (HUB / name / "refs" / "main").write_text(info.sha)
    USED.mkdir(exist_ok=True)
    (USED / name).write_text(info.sha + "\n")
    return f"fetched, {gib(need)} in {time.time() - start:.0f} s"


def main(repos: list[str]) -> int:
    HUB.mkdir(parents=True, exist_ok=True)
    USED.mkdir(exist_ok=True)
    for half in HUB.glob("models--*/blobs/*.incomplete"):  # a killed download's: never resumed, never freed
        half.unlink(missing_ok=True)
    repos = list(dict.fromkeys(repos))
    keep = {folder(r) for r in repos}
    expire(keep, time.time())
    for repo in repos:
        try:
            result = fetch(repo, keep) if valid(repo) else "not a Hub model id"
        except Exception as exc:  # one model's trouble (a cache changing under it, a full disk) stops no other
            result = f"not fetched: {why(exc)}"
        print(f"model {repo}: {result}", flush=True)
    return 0


if __name__ == "__main__":
    # Before huggingface_hub is imported: no cache-wide blob store, so a model's files stay in its
    # folder and drop() frees them.
    os.environ.update(HF_HUB_DISABLE_SHARED_BLOBS="1", HF_HUB_DISABLE_PROGRESS_BARS="1",
                      HF_HUB_DISABLE_TELEMETRY="1", HF_XET_CHUNK_CACHE_SIZE_BYTES="0")
    sys.exit(main(sys.argv[1:]))
