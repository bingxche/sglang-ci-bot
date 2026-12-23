#!/bin/bash
# One CI-autofix GPU probe, as a Spur job on crsuse2-m2m-v3-022 (submitted by gate.sh).
#
# Runs $PROBE_DIR/in/probe.py with the sglang source ($PROBE_DIR/src: python/ first on
# PYTHONPATH, and test/), in a container of the node's own rocm/sgl-dev image (never pulled:
# images are 60-100 GB), with only the GPU Spur assigned, no network and no credentials, and
# read-only the models CI jobs left on the node and those fetch.py ($PROBE_FETCH) downloaded for
# probes, first the ones $PROBE_DIR/in/models.txt names. Everything else it creates on the node
# goes when it ends; gate.sh's fetch deletes $PROBE_DIR.
set -uo pipefail

JOB="${SLURM_JOB_ID:-${SPUR_JOB_ID:-0}}"
ROOT=/mnt/m2m_nobackup/sglang-ci/autofix-probe
CI_HUB=/mnt/m2m_nobackup/sglang-ci/sglang-data/hf-cache/hub   # amd_ci_job_mi35x.sh's model cache
MODELS=/mnt/m2m_nobackup/sglang-ci/autofix-probe-models       # fetch.py's, for probes only
WORK="$ROOT/$JOB"
NAME="autofix_probe_$JOB"   # not ci_sglang_<id>: the CI jobs' clean-up owns those
EXIT_FILE="$PROBE_DIR/exit"
code=1
image=""

remove() {  # remove DIR: the container ran as root, so its files (__pycache__, .pytest_cache) need one too
    rm -rf "$1" 2>/dev/null && return 0
    [[ -n "$image" ]] && docker run --rm --network none -v "$1:/w" "$image" find /w -mindepth 1 -delete >/dev/null 2>&1
    rm -rf "$1"
}

finish() {
    docker rm -f "$NAME" "${NAME}_fetch" >/dev/null 2>&1 || true
    [[ -d "$WORK" ]] && remove "$WORK"
    echo "$code" > "$EXIT_FILE"
}
trap finish EXIT
trap 'exit 143' TERM   # Spur's time limit: still clean up and write the exit code

image="$PROBE_IMAGE"
if [[ "$image" == auto ]] || ! docker image inspect "$image" >/dev/null 2>&1; then
    want="$image"
    image=$(docker images --format '{{.Repository}}:{{.Tag}}' \
        | grep -E "^rocm/sgl-dev:.*-${PROBE_ROCM}-mi35x-[0-9]{8}$" | awk -F- '{print $NF, $0}' | sort | tail -1 | cut -d' ' -f2 || true)
    [[ -n "$image" ]] || { echo "PROBE: no rocm/sgl-dev ${PROBE_ROCM} mi35x image on $(hostname)"; exit 1; }
    [[ "$want" == auto ]] || echo "PROBE: $want is not on this node; using $image"
fi

# Leftovers of a probe whose clean-up did not run (node reboot). Only one probe runs at a time.
for c in $(docker ps -a --format '{{.Names}}' | grep -E '^autofix_probe_[0-9]+(_fetch)?$' || true); do
    [[ "$c" == "$NAME" || "$c" == "${NAME}_fetch" ]] || docker rm -f "$c" >/dev/null 2>&1 || true
done
for old in $(find "$ROOT" -mindepth 1 -maxdepth 1 -mmin +120 2>/dev/null); do
    remove "$old"
done

# The GPU Spur assigned (ROCm index) -> its render device, as amd_ci_job_mi35x.sh does.
gpu="${SPUR_JOB_GPUS:-${ROCR_VISIBLE_DEVICES:-}}"
topo=/sys/class/kfd/kfd/topology/nodes
render="" idx=0
for node in $(ls "$topo" | sort -n); do
    [[ "$(cat "$topo/$node/gpu_id")" == 0 ]] && continue
    if [[ ",$gpu," == *",$idx,"* ]]; then
        render="/dev/dri/renderD$(awk '$1 == "drm_render_minor" {print $2}' "$topo/$node/properties")"
    fi
    idx=$((idx + 1))
done
[[ -n "$render" && "$gpu" != *,* ]] || { echo "PROBE: expected one GPU, Spur assigned '$gpu'"; exit 1; }
minor="${render##*renderD}"
used=$(cat "/sys/class/drm/renderD$minor/device/mem_info_vram_used")
total=$(cat "/sys/class/drm/renderD$minor/device/mem_info_vram_total")
(( used * 100 <= total * 5 )) || { echo "PROBE: GPU $gpu already holds $((used >> 30)) GiB; not using it"; exit 1; }

mkdir -p "$WORK/probe" "$WORK/hub"
cp -a "$PROBE_DIR/src" "$WORK/probe/src"
cp "$PROBE_DIR/in/probe.py" "$WORK/probe/probe.py"
echo "PROBE: $(hostname) GPU $gpu ($render), image $image"
ci_hub_ok() {  # CI's cache only through a path with no link in it: CI's containers can write under
    # sglang-data, and this host resolves a mount's source when the container starts
    [[ -d "$CI_HUB" && "$(realpath -e "$CI_HUB")" == "$CI_HUB" ]]
}

# The models the probe names, downloaded by fetch.py (gate.sh's copy, nothing of the agent's) into
# the probes' own cache: open models only, with network but no Hub token, as this job's user, so a
# later run can drop what probes no longer name; CI's cache it only reads. With no model named it
# still runs, without network, to clear what the cache no longer needs. Its lines, and the first of
# the rest (the Hub's retries), short: the gate keeps only 20 KB of what comes before the output.
mapfile -t want < <(grep -v '^$' "$PROBE_DIR/in/models.txt" 2>/dev/null)
mkdir -p "$MODELS"
net=(--network none)
(( ${#want[@]} )) && net=()
ci=()
ci_hub_ok && ci=(--mount "type=bind,src=$CI_HUB,dst=/ci-hub,readonly")
timeout -k 10 660 docker run --rm -i --name "${NAME}_fetch" "${net[@]}" \
    --user "$(id -u):$(id -g)" --security-opt no-new-privileges --memory 32g --pids-limit 1024 --cpus 16 \
    -e HOME=/tmp -e HF_HOME=/tmp/hf --mount "type=bind,src=$MODELS,dst=/models" "${ci[@]}" \
    "$image" timeout -k 10 600 python3 -I - "${want[@]}" < "$PROBE_FETCH" 2>&1 \
    | awk '/^model / { print "PROBE: " substr($0, 1, 500); next }
           ++other <= 20 { print "PROBE: " substr($0, 1, 300) }
           END { if (other > 20) print "PROBE: (" other - 20 " more lines of the download log left out)" }'
rc=${PIPESTATUS[0]}
(( rc == 124 || rc == 137 )) && echo "PROBE: the downloads stopped after 10 minutes; the next probe naming them resumes them"

# One Hub cache, read-only, where CI's containers have theirs: links to the fetched models (only
# those fetched in full) and to CI's, each cache mounted read-only where its links point. The Hub
# offline: a model that is not there fails at once, not after the DNS retries. Offline through
# TRANSFORMERS_OFFLINE, which huggingface_hub honors when HF_HUB_OFFLINE is unset: with
# HF_HUB_OFFLINE=1, sglang's popen_launch_server launches a server that failed once more, online.
hub=(--mount "type=bind,src=$WORK/hub,dst=/sgl-data/hf-cache/hub,readonly")
if [[ -d "$MODELS/hub" ]]; then
    hub+=(--mount "type=bind,src=$MODELS/hub,dst=/sgl-data/probe-hub,readonly")
    for d in "$MODELS"/hub/models--*; do
        [[ -f "$MODELS/used/${d##*/}" ]] && ln -s "/sgl-data/probe-hub/${d##*/}" "$WORK/hub/"
    done
fi
if ci_hub_ok; then
    hub+=(--mount "type=bind,src=$CI_HUB,dst=/sgl-data/ci-hub,readonly")
    for d in "$CI_HUB"/models--* "$CI_HUB"/datasets--*; do
        [[ -d "$d" && ! -L "$WORK/hub/${d##*/}" ]] && ln -s "/sgl-data/ci-hub/${d##*/}" "$WORK/hub/"
    done
fi
mapfile -t models < <(ls "$WORK/hub" | sed -n 's/^models--//p' | sed 's/--/\//' | grep -E '^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)?$')
shown="${models[*]:0:50}"
echo "PROBE: models (read-only, offline): ${shown:-none}$( (( ${#models[@]} > 50 )) && echo " and $(( ${#models[@]} - 50 )) more")"
left=$(( 1680 - SECONDS ))   # Spur stops the job at 30 minutes; the timeout's -k and the clean-up get the rest
(( left >= 60 )) || { echo "PROBE: no time left for the script"; exit 1; }
(( left < 1500 )) && echo "PROBE: the script has $left s; the downloads took the rest"
echo "PROBE: ---- output ----"
# The script is the agent's, written from logs anyone can write: no network, Docker's default
# capabilities and seccomp (CI's containers turn seccomp off), no privilege escalation, and
# limits that keep the node's CI jobs (the other 7 GPUs) safe. Killed if it ignores the timeout's
# SIGTERM: the container is not in Spur's job, and would outlive it with its GPU and file locks.
docker run --rm --name "$NAME" --network none \
    --device=/dev/kfd --device="$render" --group-add video \
    --security-opt no-new-privileges \
    --memory 200g --pids-limit 4096 --cpus 24 \
    --shm-size 16g --ulimit nofile=65536:65536 \
    -v "$WORK/probe:/probe" -w /probe -e PYTHONPATH=/probe/src/python -e HIP_VISIBLE_DEVICES=0 \
    "${hub[@]}" -e HF_HOME=/sgl-data/hf-cache -e HF_HUB_CACHE=/sgl-data/hf-cache/hub -e TRANSFORMERS_OFFLINE=1 \
    "$image" timeout -k 30 "$(( left < 1500 ? left : 1500 ))" python3 /probe/probe.py 2>&1
code=$?
echo "PROBE: ---- exit $code ----"
