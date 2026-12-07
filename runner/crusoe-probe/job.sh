#!/bin/bash
# One CI-autofix GPU probe, as a Spur job on crsuse2-m2m-v3-022 (submitted by gate.sh).
#
# Runs $PROBE_DIR/in/probe.py with the sglang source ($PROBE_DIR/src: python/ first on
# PYTHONPATH, and test/), in a container of the node's own rocm/sgl-dev image (never pulled:
# images are 60-100 GB), with only the GPU Spur assigned, no network and no credentials.
# Everything it creates on the node goes when it ends; gate.sh's fetch deletes $PROBE_DIR.
set -uo pipefail

JOB="${SLURM_JOB_ID:-${SPUR_JOB_ID:-0}}"
ROOT=/mnt/m2m_nobackup/sglang-ci/autofix-probe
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
    docker rm -f "$NAME" >/dev/null 2>&1 || true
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
for c in $(docker ps -a --format '{{.Names}}' | grep -E '^autofix_probe_[0-9]+$' || true); do
    [[ "$c" == "$NAME" ]] || docker rm -f "$c" >/dev/null 2>&1 || true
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

mkdir -p "$WORK"
cp -a "$PROBE_DIR/src" "$WORK/src"
cp "$PROBE_DIR/in/probe.py" "$WORK/probe.py"
echo "PROBE: $(hostname) GPU $gpu ($render), image $image"
echo "PROBE: ---- output ----"
# The script is the agent's, written from logs anyone can write: no network, Docker's default
# capabilities and seccomp (CI's containers turn seccomp off), no privilege escalation, and
# limits that keep the node's CI jobs (the other 7 GPUs) safe.
docker run --rm --name "$NAME" --network none \
    --device=/dev/kfd --device="$render" --group-add video \
    --security-opt no-new-privileges \
    --memory 200g --pids-limit 4096 --cpus 24 \
    --shm-size 16g --ulimit nofile=65536:65536 \
    -v "$WORK:/probe" -w /probe -e PYTHONPATH=/probe/src/python -e HIP_VISIBLE_DEVICES=0 \
    "$image" timeout 1500 python3 /probe/probe.py 2>&1
code=$?
echo "PROBE: ---- exit $code ----"
