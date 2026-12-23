#!/bin/bash
# CI autofix's GPU probes on Crusoe: the only command the probe key may run.
#
# Installed on crs-m2m-cpu-spur-arc-016 as z1_sglangci (~/autofix-probe/gate.sh) and bound to
# the key in ~/.ssh/authorized_keys with command="...gate.sh",from="<runner host>",restrict.
# The client is scripts/autofix_probe.py. SSH_ORIGINAL_COMMAND is one of:
#
#   submit <id> <sha> <rocm> <image|auto>   stdin: tar.gz with probe.py, optionally patch.diff and
#                                           models.txt (Hub models job.sh downloads with fetch.py first)
#   status <id>                             PENDING | RUNNING | UNKNOWN | DONE <exit code> | GONE
#   fetch <id>                              the probe's output; then its files are deleted
#   cancel <id>                             scancel, then its files are deleted
#
# A submit is REFUSED, never queued, when the probe could get in anyone's way: another probe is
# running, a job waits in the sglang CI partition, v3-022 has no free GPU, PR Test (AMD) starts
# within the probe's 30 minutes or is running, the queue cannot be read, or the day's quota is
# used. The job gets one GPU of v3-022 for at most 30 minutes.
set -euo pipefail

HOME_DIR=/home/z1_sglangci
BASE="$HOME_DIR/autofix-probe"
STATE="$HOME_DIR/.autofix_probe"           # per-probe input and output; NFS, seen by the node
MIRROR=/var/tmp/autofix-probe/sglang.git   # local disk on arc-016
NODE=crsuse2-m2m-v3-022
MAX_PER_DAY=40
MAX_FILE_BYTES=2000000
MAX_MODELS=8   # Hub repo ids per probe, each as MODEL_RE, without "--" or "..": nothing for a shell or a path
MODEL_RE='^[A-Za-z0-9]([A-Za-z0-9._-]{0,94}[A-Za-z0-9])?/[A-Za-z0-9]([A-Za-z0-9._-]{0,94}[A-Za-z0-9])?$'

set -a
# shellcheck disable=SC1091
. "$BASE/env"   # SLURM_PARTITION/ACCOUNT/QOS and SPUR_* from the sglang runner's .env
set +a
mkdir -p "$STATE"
chmod 700 "$STATE"

echo "$(date -u +%FT%TZ) ${SSH_CLIENT%% *} ${SSH_ORIGINAL_COMMAND:-}" >> "$BASE/access.log"
read -r -a ARGS <<< "${SSH_ORIGINAL_COMMAND:-}"
CMD="${ARGS[0]:-}"
ID="${ARGS[1]:-}"
[[ "$ID" =~ ^[A-Za-z0-9_-]{1,64}$ ]] || { echo "ERROR bad id"; exit 2; }
DIR="$STATE/$ID"

refuse() { echo "REFUSED $*"; exit 0; }

# Leftovers of probes nobody fetched: a day is far longer than any probe.
sweep() {
    find "$STATE" -mindepth 1 -maxdepth 1 -type d -mmin +1440 | while read -r d; do
        [[ -f "$d/jobid" ]] && scancel "$(cat "$d/jobid")" 2>/dev/null || true
        rm -rf "$d"
    done
}

gpus_in_use() {  # GPUs held on $NODE by running jobs: "gpu:8/node" (exclusive) or "gpu:N"
    local out
    out=$(squeue -w "$NODE" -t R -h -o "%b") || return 1
    awk 'NF { if (split($1, a, "gpu:") > 1) s += a[2] + 0; else s += 8 } END { print s + 0 }' <<< "$out"
}

in_ci_window() {  # PR Test (AMD) starts at 01:00 and 13:00 UTC, its weekly legs Sat/Sun 04:00
    local hm dow start
    hm=$((10#$(date -u +%H) * 60 + 10#$(date -u +%M)))
    dow=$(date -u +%u)
    # A probe holds its GPU up to 30 minutes after Spur starts it (about 2): start no later than
    # 35 minutes before; stay away while the run's jobs are being scheduled.
    for start in 60 780; do
        (( hm >= start - 35 && hm < start + 60 )) && return 0
    done
    (( (dow == 6 || dow == 7) && hm >= 240 - 35 && hm < 300 )) && return 0
    return 1
}

case "$CMD" in
submit)
    SHA="${ARGS[2]:-}"; ROCM="${ARGS[3]:-}"; IMAGE="${ARGS[4]:-auto}"
    [[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || { echo "ERROR bad sha"; exit 2; }
    [[ "$ROCM" =~ ^rocm[0-9]+$ ]] || { echo "ERROR bad rocm"; exit 2; }
    [[ "$IMAGE" == auto || "$IMAGE" =~ ^rocm/sgl-dev:[A-Za-z0-9._-]+$ ]] || { echo "ERROR bad image"; exit 2; }
    [[ -e "$DIR" ]] && { echo "ERROR id in use"; exit 2; }
    sweep
    exec 9> "$STATE/.lock"
    flock -n 9 || refuse "another probe is being submitted"
    probes=$(squeue -p "$SLURM_PARTITION" -h -n autofix-probe -o %i) || refuse "cannot read the queue"
    [[ -n "$probes" ]] && refuse "another probe is running"
    waiting=$(squeue -p "$SLURM_PARTITION" -t PD -h -o %i) || refuse "cannot read the queue"
    [[ -n "$waiting" ]] && refuse "a CI job is waiting for a node"
    used=$(gpus_in_use) || refuse "cannot read the queue"
    (( used <= 7 )) || refuse "$NODE has no free GPU"
    in_ci_window && refuse "PR Test (AMD) starts within 35 minutes or is running"
    COUNT="$STATE/.count-$(date -u +%F)"
    n=$(( $(cat "$COUNT" 2>/dev/null || echo 0) + 1 ))
    (( n <= MAX_PER_DAY )) || refuse "the day's $MAX_PER_DAY probes are used"
    find "$STATE" -maxdepth 1 -name '.count-*' -mtime +2 -delete

    mkdir -m 700 "$DIR"
    trap 'rm -rf "$DIR"' ERR
    head -c $((MAX_FILE_BYTES + 1)) > "$DIR/input.tgz"
    mkdir "$DIR/in" "$DIR/src"
    # Only these names, as plain files, each capped while it is written: a crafted archive
    # cannot place anything else, link anywhere, or expand to fill /home.
    for f in probe.py patch.diff models.txt; do
        tar -xzOf "$DIR/input.tgz" "$f" 2>/dev/null | head -c $((MAX_FILE_BYTES + 1)) > "$DIR/in/$f" || true
        (( $(stat -c %s "$DIR/in/$f") <= MAX_FILE_BYTES )) || { rm -rf "$DIR"; echo "ERROR $f too large"; exit 2; }
    done
    [[ -s "$DIR/in/probe.py" ]] || { rm -rf "$DIR"; echo "ERROR no probe.py"; exit 2; }
    named=0
    while IFS= read -r m || [[ -n "$m" ]]; do
        [[ -n "$m" ]] || continue
        named=$((named + 1))
        if (( named > MAX_MODELS )) || ! [[ "$m" =~ $MODEL_RE ]] || [[ "$m" == *--* || "$m" == *..* ]]; then
            rm -rf "$DIR"; echo "ERROR bad model list (at most $MAX_MODELS Hub ids <org>/<name>)"; exit 2
        fi
    done < "$DIR/in/models.txt"

    if [[ ! -d "$MIRROR" ]]; then
        mkdir -p "$(dirname "$MIRROR")"
        timeout 600 git clone -q --bare --filter=blob:none https://github.com/sgl-project/sglang "$MIRROR"
    fi
    timeout 300 git -C "$MIRROR" fetch -q --filter=blob:none origin "$SHA" \
        || { rm -rf "$DIR"; echo "ERROR cannot fetch $SHA"; exit 2; }
    timeout 300 git -C "$MIRROR" archive "$SHA" python test | tar -x -C "$DIR/src"
    if [[ -s "$DIR/in/patch.diff" ]]; then
        (cd "$DIR/src" && git apply --include='python/*' --include='test/*' "$DIR/in/patch.diff") \
            || { rm -rf "$DIR"; echo "ERROR patch does not apply"; exit 2; }
    fi
    JOB=$(sbatch --parsable -p "$SLURM_PARTITION" -A "$SLURM_ACCOUNT" -q "$SLURM_QOS" \
        -N1 -w "$NODE" --gres=gpu:1 -t 30 -J autofix-probe --output "$DIR/out.txt" --error "$DIR/err.txt" \
        --export=ALL,PROBE_DIR="$DIR",PROBE_ROCM="$ROCM",PROBE_IMAGE="$IMAGE",PROBE_FETCH="$BASE/fetch.py" "$BASE/job.sh")
    echo "${JOB%%;*}" > "$DIR/jobid"
    echo "$n" > "$COUNT"
    echo "SUBMITTED ${JOB%%;*}"
    ;;
status)
    [[ -d "$DIR" ]] || { echo GONE; exit 0; }
    [[ -f "$DIR/exit" ]] && { echo "DONE $(cat "$DIR/exit")"; exit 0; }
    jid=$(cat "$DIR/jobid")
    st=$(squeue -j "$jid" -h -o %t 2>/dev/null || true)
    case "$st" in
        PD) echo PENDING; exit 0 ;;
        R|CG) echo RUNNING; exit 0 ;;
    esac
    # Not in the queue, or the queue did not answer. A finished job's exit file may not be
    # visible over NFS yet; only a job the controller reports ended without one is lost.
    sleep 10
    ls "$DIR" > /dev/null
    [[ -f "$DIR/exit" ]] && { echo "DONE $(cat "$DIR/exit")"; exit 0; }
    state=$(scontrol show job "$jid" 2>/dev/null | grep -o 'JobState=[A-Z_]*' || true)
    case "$state" in
        JobState=PENDING) echo PENDING ;;
        JobState=RUNNING|JobState=COMPLETING|JobState=CONFIGURING) echo RUNNING ;;
        JobState=*) echo "DONE lost" ;;
        *) echo UNKNOWN ;;
    esac
    ;;
fetch)
    [[ -d "$DIR" ]] || { echo GONE; exit 0; }
    # The size as read through an open file: stat can return an NFS client's stale size.
    if (( $(wc -c 2>/dev/null < "$DIR/out.txt" || echo 0) > 220000 )); then
        # job.sh's own lines (the node, the image, the models; at most 20 KB) however long the
        # script's output is, then the output's tail, which cannot reach back into them
        { sed '/^PROBE: ---- output ----$/q' "$DIR/out.txt" | head -c 20000; } || true
        echo "PROBE: ... (the output's middle is cut)"
        tail -c 200000 "$DIR/out.txt" 2>/dev/null || true
    else
        head -c 220000 "$DIR/out.txt" 2>/dev/null || true
    fi
    [[ -s "$DIR/err.txt" ]] && { echo "---- stderr ----"; tail -c 20000 "$DIR/err.txt"; }
    rm -rf "$DIR"
    ;;
cancel)
    [[ -f "$DIR/jobid" ]] && scancel "$(cat "$DIR/jobid")" 2>/dev/null || true
    rm -rf "$DIR"
    echo CANCELLED
    ;;
*)
    echo "ERROR unknown command"; exit 2 ;;
esac
