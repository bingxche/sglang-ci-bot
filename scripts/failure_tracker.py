#!/usr/bin/env python3
"""Long-lived per-workflow Failure Trackers on the upstream sglang repo.

This is the **persistence half** of the CI transparency feature. It maintains
one long-lived GitHub issue *per tracked workflow* on ``sgl-project/sglang``,
each a **Failure Tracker** recording every test failure that workflow has ever
shown — so a test that has been red for two months keeps an accurate "Broken
since" date forever, independent of GitHub's log-retention window or the daily
report's short rolling lookback. The goal is transparency: one unified place
where anyone can see every AMD CI failure and exactly how long it has been red.

Design — content (agent) vs state (code), and why they are decoupled
--------------------------------------------------------------------

- **Content (what failed)** is found by a small, dedicated agent task
  (``Task: Failure Tracker Data`` in ``agent/tasks/failure-tracker-data.md``). It reads the SAME
  per-job analyses the daily report is built from, and emits ONLY a compact
  JSON array (one row per failing test, tagged with its ``workflow``). Because
  its output is tiny and singular — not appended to the giant Daily
  Cross-Workflow Summary prose — the model does not drop it (the earlier
  "append to the summary output" approach was observed to silently omit the
  block under output pressure).

- **State (first_seen / days seen / dedup)** is owned by deterministic code
  here. Per normalized ``(test_file, test_function)`` within each workflow's
  issue we keep ``first_seen`` verbatim in a hidden (compressed) JSON blob in the issue
  body for as long as the failure keeps recurring; one quiet for 30 days
  moves to a one-line archive. An LLM is never asked to remember dates.

Decoupling from the daily report
---------------------------------

The tracker is NOT run inline by each per-workflow monitor job (that would
race: up to 8 summary rebuilds per tick, each seeing partial data). Instead a
single ``finalize`` job in ``ci-monitor.yml`` runs this module ONCE after the
whole matrix completes, when today's daily issue is fully populated.

Extensibility
-------------

Add a workflow to ``TRACKED_WORKFLOWS`` and it gets its own Failure Tracker
issue. The engine is fully generic over the workflow; nothing else changes.
"""

import argparse
import base64
import json
import logging
import os
import re
import sys
import time
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))

from monitor_ci import (
    find_daily_issue,
    find_workflow_comment_parts,
    get_issue_comments,
    parse_job_analyses_from_comment,
)
from utils import (
    GH_TIMEOUT,
    REPO,
    claude_code_analyze,
    claude_code_available,
    create_github_issue,
    ensure_sglang_repo,
    get_issue,
    gh_get,
    gh_headers,
    update_issue_body,
)

log = logging.getLogger("failure-tracker")


# ---------------------------------------------------------------------------
# Config — add a workflow here and it gets its own upstream tracker issue.
# ---------------------------------------------------------------------------

TRACKED_WORKFLOWS: dict[str, dict] = {
    "pr-test-amd.yml": {
        "title": "[Failure Tracker] PR Test (AMD)",
        # Older titles this tracker issue may already exist under, so we
        # migrate (rename) the existing issue instead of creating a duplicate.
        "legacy_titles": ["[CI Tracker] PR Test (AMD) — Persistent Failure Ledger"],
        "display": "PR Test (AMD)",
    },
    # To extend, e.g.:
    # "nightly-test-amd.yml": {
    #     "title": "[Failure Tracker] Nightly Test (AMD)",
    #     "legacy_titles": [],
    #     "display": "Nightly Test (AMD)",
    # },
}

TRACKER_LABEL = "ci-failure-tracker"

# With FAILURE_TRACKER_SOURCE=shadow, each tracker is also rendered from the CI ledger into an
# issue of the bot repo under this title and label, to compare with the upstream one.
SHADOW_TITLE = "{title} (shadow, from the CI ledger)"
SHADOW_LABEL = "ci-failure-tracker-shadow"
# Before a fix PR the ledger found by its files, which no agent named: a lead.
_LEAD = "⚠️ "

# A failure not seen for this many days moves to the one-line Archived list.
# One still failing keeps its first_seen however old it is.
RETENTION_DAYS = 30
# An archived failure is dropped after this many days without being seen.
ARCHIVE_KEEP_DAYS = 180

# Body budget, kept below GitHub's 262,144-byte cap (GITHUB_ISSUE_BODY_MAX_BYTES):
# over the cap GitHub answers 200 but keeps the old body, which froze
# sgl-project/sglang#45847 from 2026-10-25 and #37451 from 2026-09-03. Past
# it, the oldest archived entries go first, then the oldest quiet ones.
MAX_BODY_BYTES = 250_000
READ_BACK_DELAY_SECS = 5

# State blob layout. Versions 1 (a flat {key: entry} dict) and 2 (with row
# IDs) are upgraded on load by upgrade_state().
STATE_VERSION = 3

# Body markers (generic, shared across all per-workflow tracker issues — they
# are scoped inside each issue's own body). We always rewrite the FULL body,
# so these markers exist only for recovering the persisted state blob.
BODY_START = "<!-- ci-failure-tracker:start -->"
BODY_END = "<!-- ci-failure-tracker:end -->"
STATE_PREFIX = "<!-- ci-failure-tracker-state:"
STATE_SUFFIX = "-->"
# A blob that starts with this is zlib + base64; plain JSON (older bodies) is still read.
STATE_ZLIB = "z:"

# Legacy marker from the first single-workflow prototype (issue #27937 was
# created with it). Read-compat only, so that issue migrates seamlessly to
# the generic markers on its next update without losing first_seen history.
_LEGACY_STATE_PREFIX = "<!-- pr-test-amd-tracker-state:"

# Markers the agent wraps its JSON data block in.
DATA_START = "<!-- ci-failure-tracker-data:start -->"
DATA_END = "<!-- ci-failure-tracker-data:end -->"

_DATA_BLOCK_RE = re.compile(
    re.escape(DATA_START) + r"(.*?)" + re.escape(DATA_END), re.DOTALL,
)
_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.MULTILINE)


def _state_re(prefix: str) -> re.Pattern:
    return re.compile(re.escape(prefix) + r"(.*?)" + re.escape(STATE_SUFFIX), re.DOTALL)


# ---------------------------------------------------------------------------
# 1. Parse the agent's JSON data block (content handoff)
# ---------------------------------------------------------------------------

def extract_tracker_rows(agent_text: str) -> list[dict] | None:
    """Pull the JSON failure array out of the agent's data block.

    Returns the parsed list, or ``None`` if no parseable block was found
    (caller then falls back to deterministic extraction). An explicitly
    empty ``[]`` returns ``[]`` (a valid "no failures" answer).
    """
    if not agent_text:
        return None
    m = _DATA_BLOCK_RE.search(agent_text)
    inner = m.group(1) if m else agent_text
    inner = _FENCE_RE.sub("", inner).strip()
    if not inner:
        return [] if m else None
    # Tolerate prose around a bare array when markers are missing.
    if not m:
        lb, rb = inner.find("["), inner.rfind("]")
        if lb == -1 or rb == -1 or rb < lb:
            return None
        inner = inner[lb : rb + 1]
    try:
        rows = json.loads(inner)
    except json.JSONDecodeError as exc:
        log.warning("Could not parse tracker data block (%s)", exc)
        return None
    if not isinstance(rows, list):
        return None
    return [r for r in rows if isinstance(r, dict)]


# ---------------------------------------------------------------------------
# 2. Deterministic fallback — parse the per-job `### Failed Tests` table.
# ---------------------------------------------------------------------------

_CELL = r"\s*`?(.*?)`?\s*"
_FAILED_ROW_RE = re.compile(
    r"^\|" + _CELL + r"\|" + _CELL + r"\|(.*?)\|(.*)$",
)
_CLUSTER_RE = re.compile(r"^###\s+Failure Cluster\s*$(.*?)(?=^###|\Z)", re.MULTILINE | re.DOTALL)
_REGRESSION_RE = re.compile(r"^###\s+Regression Status\s*$(.*?)(?=^###|\Z)", re.MULTILINE | re.DOTALL)
_FAILED_TESTS_SECTION_RE = re.compile(
    r"^###\s+Failed Tests\s*$(.*?)(?=^###|\Z)", re.MULTILINE | re.DOTALL,
)


def _first_line(text: str) -> str:
    for ln in (text or "").splitlines():
        ln = ln.strip()
        if ln:
            return ln
    return ""


def deterministic_rows(workflow: str, analyses: list[dict]) -> list[dict]:
    """Fallback extractor: scope-parse each per-job analysis block.

    Scoped strictly to the ``### Failed Tests`` section of a SINGLE already
    isolated per-job analysis (never a loose whole-comment scan), so it does
    not repeat the over-matching that produced fake rows in the past.
    """
    rows: list[dict] = []
    for ja in analyses:
        text = ja.get("analysis") or ""
        run_url = (ja.get("run_url") or "").rstrip("/")
        job_id = ja.get("job_id")
        job_url = f"{run_url}/job/{job_id}" if run_url and job_id else run_url
        cluster_m = _CLUSTER_RE.search(text)
        cluster = _first_line(cluster_m.group(1)) if cluster_m else ""
        reg_m = _REGRESSION_RE.search(text)
        status = _first_line(reg_m.group(1)) if reg_m else ""
        sect = _FAILED_TESTS_SECTION_RE.search(text)
        if not sect:
            continue
        for line in sect.group(1).splitlines():
            line = line.strip()
            if not line.startswith("|") or "---" in line:
                continue
            m = _FAILED_ROW_RE.match(line)
            if not m:
                continue
            tf, fn, err = m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
            if not tf or tf.lower() in ("test file", "test_file"):
                continue
            rows.append({
                "workflow": workflow,
                "test_file": tf,
                "test_function": fn,
                "cluster": cluster,
                "error": err,
                "status": status,
                "job_url": job_url,
                "job_id": job_id,
                "run_started_at": ja.get("started_at") or "",
            })
    return rows


# ---------------------------------------------------------------------------
# 3. State persistence (the part the agent must NOT own)
# ---------------------------------------------------------------------------
#
# State (version 3):
#   {"version": 3,
#    "active":  {"<test_file>::<test_function>": {test_file, test_function,
#                cluster, error, job_url, job_name, job_id, detail_url, fix_pr,
#                first_seen, last_seen, fail_runs, failed, observed, streak, variants,
#                back_from}},
#    "archive": [[key, first_seen, last_seen, failed, observed, error], ...],
#    "runs":    {"<run id>": [created_at, "rocm10"], ...}}
#
# ``fail_runs`` lists the scheduled runs (IDs) the test failed in. ``failed``
# (those inside the run window), ``observed`` (completed scheduled runs of
# the same ROCm variant since its first failing run) and ``streak`` (failing
# runs in a row, newest first) are recomputed every tick by
# apply_run_stats(). ``runs`` caches each finished run's creation time and
# variant (collect_runs()). ``back_from`` is the old last_seen of a failure
# that returned from the archive. Version 2 counted days and carried row
# IDs; both were dropped to follow sgl-project/sglang#17050, which counts runs.

# "N/A", "unknown (likely test_x[17])", ... name no function.
_PLACEHOLDER_FN_RE = re.compile(
    r"^(?:n/?a|none|unknown|unidentified|unconfirmed|—|-|\?)(?=\s|\(|$)", re.IGNORECASE,
)
# A trailing " (...)" note the agent appends, e.g. "test_x[17] (most likely; ...)".
_ANNOTATION_RE = re.compile(r"\s+\(.*\)\s*$")
# A parenthesised job name the agent appends to a step, e.g.
# "(multimodal-gen-test-1-gpu-amd (rocm724, 2))".
_JOB_HINT_RE = re.compile(r"amd|rocm\d|mi3\d|not a test", re.IGNORECASE)
# The agent's many ways of naming a failed step: "step: X", "step timeout: X",
# "step 'X' timeout", "pre-flight step X failed", "(step-level) X", ...
_STEP_RE = re.compile(
    r"^(?:n/a:\s*)?(?:\((?:step|step-level)\)\s*|(?:pre-flight\s+)?step(?:\s+timeout)?\b\s*:?\s*)(.+)$",
    re.IGNORECASE,
)
_STEP_OUTCOME_RE = re.compile(r"\s+(?:failed|timed out|timeout)\s*$", re.IGNORECASE)
_LOST_PREFIX = "runner lost during "
# One test name: Class.method or function, an optional parametrize suffix.
_TEST_NAME_RE = re.compile(r"^[A-Za-z_][\w.*]*(?:\[.*\])?$")
_RUN_ID_RE = re.compile(r"/actions/runs/(\d+)")


def _strip_job_parens(text: str) -> str:
    """Drop trailing "(...)" groups that name a job, keeping ones like "(1-GPU)"."""
    text = text.strip()
    while text.endswith(")"):
        depth = 0
        for i in range(len(text) - 1, -1, -1):
            depth += {")": 1, "(": -1}.get(text[i], 0)
            if depth == 0:
                break
        else:
            return text
        if not _JOB_HINT_RE.search(text[i + 1 : -1]):
            return text
        text = text[:i].rstrip()
    return text


def _step_name(name: str) -> str:
    name = name.split(", ", 1)[0].strip()
    name = _STEP_OUTCOME_RE.sub("", name).strip()
    return name.strip("'\"‘’").strip()


def _canonical_descriptor(text: str) -> str:
    """One form for a failure outside a test: ``step: X`` or ``runner lost during X``."""
    text = _strip_job_parens(text)
    if text.lower().startswith(_LOST_PREFIX):
        return _LOST_PREFIX + _step_name(text[len(_LOST_PREFIX):])
    m = _STEP_RE.match(text)
    return f"step: {_step_name(m.group(1))}" if m else text


def canonical_test(test_file: str, test_function: str) -> tuple[str, str]:
    """Normalize the agent's test names so one failure keeps one key.

    The agent writes the same test as ``Class::fn`` one day and ``Class.fn``
    the next, and adds notes like ``(most likely ...)``; each variant used to
    start a new row with a new "Broken since". A failure outside a test gets
    one descriptor form (``_canonical_descriptor``).
    """
    # Test names never contain backticks; the agent's Markdown leaves stray ones.
    tf = (test_file or "").replace("`", "").strip()
    if tf.startswith("./"):
        tf = tf[2:]
    fn = _ANNOTATION_RE.sub("", (test_function or "").replace("`", "").strip())
    if _PLACEHOLDER_FN_RE.match(fn):
        fn = ""
    if not fn:
        tf = _canonical_descriptor(tf)
    return tf, fn.replace("::", ".")


def _split_top_level(text: str, sep: str) -> list[str]:
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(text):
        depth += {"[": 1, "]": -1, "(": 1, ")": -1}.get(ch, 0)
        if depth == 0 and text.startswith(sep, i):
            parts.append(text[start:i])
            start = i + len(sep)
    parts.append(text[start:])
    return parts


def split_tests(test_file: str, test_function: str) -> list[tuple[str, str]]:
    """Canonical (file, function) pairs; one agent row may name several tests.

    The analysis's Failed Tests table sometimes puts several tests in one cell
    (``test_a, test_b[x / y]``, ``test_c[1], [2]``); each becomes its own row.
    Text that is not a test name (``10 tests``, ``subtest ...``) is dropped.
    """
    tf, fn = canonical_test(test_file, test_function)
    if not fn:
        return [(tf, fn)]
    fn = _split_top_level(fn, ": ")[0]
    names: list[str] = []
    base = ""
    for part in _split_top_level(fn, ","):
        part = part.strip()
        if part.startswith("[") and base:
            part = base + part
        if not _TEST_NAME_RE.match(part):
            continue
        stem, bracket, params = part.partition("[")
        base = stem
        variants = params[:-1].split(" / ") if bracket and " / " in params else None
        if variants:
            names += [f"{stem}[{v.strip()}]" for v in variants if v.strip()]
        else:
            names.append(part)
    # "test_x[*]" means every variant, the same as the bare name.
    names = [n[:-3] if n.endswith("[*]") else n for n in names]
    names = list(dict.fromkeys(names)) or [fn]
    return [(tf, n) for n in names]


def _run_id(url: str) -> str:
    m = _RUN_ID_RE.search(url or "")
    return m.group(1) if m else ""


def _load_raw_state(body: str) -> dict:
    for prefix in (STATE_PREFIX, _LEGACY_STATE_PREFIX):
        m = _state_re(prefix).search(body or "")
        if not m:
            continue
        try:
            text = m.group(1).strip()
            if text.startswith(STATE_ZLIB):
                text = zlib.decompress(base64.b64decode(text[len(STATE_ZLIB):])).decode("utf-8")
            state = json.loads(text)
            if isinstance(state, dict):
                return state
        except (ValueError, zlib.error) as exc:
            log.warning("State blob (%s) corrupt (%s); ignoring", prefix, exc)
    return {}


def _absorb(active: dict, entry: dict) -> None:
    """Add ``entry`` under its canonical key(s), merging with existing ones."""
    for tf, fn in split_tests(entry.get("test_file") or "", entry.get("test_function") or ""):
        if not tf and not fn:
            continue
        new = {**entry, "test_file": tf, "test_function": fn}
        key = f"{tf}::{fn}"
        old = active.get(key)
        if old is None:
            active[key] = new
            continue
        if new.get("last_seen", "") >= old.get("last_seen", ""):
            newer, older = new, old
        else:
            newer, older = old, new
        merged = {**older, **newer}
        firsts = [d for d in (old.get("first_seen"), new.get("first_seen")) if d]
        if firsts:
            merged["first_seen"] = min(firsts)
        if "fail_runs" in old or "fail_runs" in new:
            merged["fail_runs"] = sorted(set(old.get("fail_runs", [])) | set(new.get("fail_runs", [])))
        active[key] = merged


def upgrade_state(raw: dict) -> dict:
    """Return a version-3 state from any stored layout, keys re-normalized.

    Entries from older versions have no ``fail_runs``; needs_backfill() spots
    them so the caller can rebuild their runs from the daily issues once.
    """
    version = raw.get("version")
    if version == STATE_VERSION and raw.get("exact"):
        # The ledger's keys name each test as it ran, and the analyses' were made canonical when
        # merged: none is made canonical again (a cause "RuntimeError: x" is no list of tests), also
        # once the analyses write the tracker again.
        return {"version": STATE_VERSION, "exact": True, **({"source": "ledger"} if raw.get("source") == "ledger" else {}),
                "active": {k: e for k, e in (raw.get("active") or {}).items() if isinstance(e, dict)},
                "archive": [a for a in raw.get("archive") or [] if isinstance(a, list) and len(a) == 6],
                "runs": raw.get("runs") if isinstance(raw.get("runs"), dict) else {}}
    if version == STATE_VERSION:
        old_active = [e for e in (raw.get("active") or {}).values() if isinstance(e, dict)]
        archive_rows = [a for a in raw.get("archive") or [] if isinstance(a, list) and len(a) == 6]
    else:
        if version == 2:
            old_active = [e for e in (raw.get("active") or {}).values() if isinstance(e, dict)]
        else:  # version 1: a flat {key: entry} dict
            old_active = [e for e in raw.values() if isinstance(e, dict)]
        old_active = [
            {k: v for k, v in e.items()
             if k not in ("id", "seen_days", "streak_start", "status", "run_started_at")}
            for e in old_active
        ]
        # Version 2 archive rows: [id, key, first, last, seen_days, error]; the
        # day count is not a run count, so it is dropped.
        archive_rows = [
            [a[1], a[2], a[3], 0, 0, a[5]] for a in raw.get("archive") or []
            if version == 2 and isinstance(a, list) and len(a) >= 6
        ]
    active: dict = {}
    for e in old_active:
        _absorb(active, e)
    archive: dict = {}
    for key, first, last, failed, observed, err in archive_rows:
        tf, _, fn = key.partition("::")
        for ctf, cfn in split_tests(tf, fn):
            ckey = f"{ctf}::{cfn}"
            if ckey in active:
                continue
            old = archive.get(ckey)
            if old is None or last > old[2]:
                archive[ckey] = [ckey, min(first, old[1]) if old else first, last, failed, observed, err]
    runs = raw.get("runs") if version == STATE_VERSION and isinstance(raw.get("runs"), dict) else {}
    return {"version": STATE_VERSION, "active": active, "archive": list(archive.values()),
            "runs": runs}


def load_state(body: str) -> dict:
    """Recover the persisted tracker state (any version, legacy marker too)."""
    return upgrade_state(_load_raw_state(body))


def needs_backfill(state: dict) -> bool:
    """True if some entry predates run counting (no ``fail_runs`` yet)."""
    return any("fail_runs" not in e for e in state["active"].values())


def merge_state(state: dict, rows: list[dict], today: str, detail_base: str, exact: bool = False) -> dict:
    """Merge today's failures into the tracker; first_seen is kept while it fails.

    - Active key → keep ``first_seen``; record the row's run in ``fail_runs``.
    - Archived key → back to active, dated today, with ``back_from`` set to
      the day it was last seen before; its run history starts again. One
      archived before ``RETENTION_DAYS`` quiet days (for the size bound, or a
      day merged again from before its archive) resumes its Broken since.
    - New key → ``first_seen = last_seen = today``.
    - Absent key → untouched → renders under "No longer failing".

    A day earlier than a failure's ``last_seen`` (the CI ledger's trackers merge days again) adds
    only its run: it neither ends the failure nor replaces its newer job, error or links, nor brings
    back an archived one it failed before, nor joins one that failed again after as long as an
    archive takes (came back) the failure before. With
    *exact*, a row names one test as it ran (the ledger's), not the agent's text to normalize.
    """
    active, archive = state["active"], state["archive"]
    for r in rows:
        job_id = r.get("job_id")
        latest = {
            "cluster": (r.get("cluster") or "").strip(),
            "error": _one_line(r.get("error") or ""),
            "job_url": (r.get("job_url") or "").strip(),
            "job_name": (r.get("job_name") or "").strip(),
            "job_id": job_id,
            "detail_url": f"{detail_base}{job_id}" if detail_base and job_id else "",
        }
        if "fix_pr" in r:  # "" = the analysis found none
            latest["fix_pr"] = r["fix_pr"]
        if r.get("keep_detail"):  # its block is not in the day's issue yet: the link the failure had stays
            del latest["detail_url"]
        run_id = _run_id(latest["job_url"])
        tests = [(r.get("test_file") or "", r.get("test_function") or "")] if exact else \
            split_tests(r.get("test_file") or "", r.get("test_function") or "")
        for tf, fn in tests:
            if not tf and not fn:
                continue
            key = f"{tf}::{fn}"
            e = active.get(key)
            if e is None:
                back = next((a for a in archive if a[0] == key), None)
                if back is not None and today <= back[2]:
                    continue  # a day merged again, which the archived failure already holds
                resumed = back is not None and _days_between(back[2], today) <= RETENTION_DAYS
                e = {"back_from": back[2]} if back is not None and not resumed else {}
                if back is not None:
                    archive.remove(back)
                e.update(first_seen=back[1] if resumed else today, fail_runs=[])
                active[key] = e
            if _days_between(today, e.get("first_seen") or "") > RETENTION_DAYS:
                continue  # a day merged again from the failure before (one that came back is as long quiet)
            if run_id and run_id not in e.setdefault("fail_runs", []):
                e["fail_runs"].append(run_id)
            if today >= (e.get("last_seen") or ""):
                kept = e.get("fix_pr") or ""
                e.update(latest, test_file=tf, test_function=fn, last_seen=today)
                if (latest.get("fix_pr") or "").startswith(_LEAD) and kept and not kept.startswith(_LEAD):
                    e["fix_pr"] = kept  # a PR found by its files is no word against one an agent named
    return state


_SAME_FILE = {"same file", "same", "same as above", "ditto", "〃"}


def record_table_runs(state: dict, analyses: list[dict]) -> int:
    """Add each analysis's run to the tracked tests its Failed Tests table names.

    The agent reports one row per test, from its latest run, so a test that
    failed in two runs of the same day would be counted once. The tables list
    every failing job; only tests already tracked are touched. Returns how
    many (test, run) pairs were added.
    """
    added = 0
    for ja in analyses:
        run_id = _run_id(ja.get("run_url") or "")
        if not run_id:
            continue
        prev_file = ""
        for row in deterministic_rows("", [ja]):
            # Tables often write "same file" for the row above's file.
            if row["test_file"].lower().strip(" .") in _SAME_FILE and prev_file:
                row["test_file"] = prev_file
            prev_file = row["test_file"]
            for tf, fn in split_tests(row["test_file"], row["test_function"]):
                e = state["active"].get(f"{tf}::{fn}")
                if e is not None and run_id not in e.setdefault("fail_runs", []):
                    e["fail_runs"].append(run_id)
                    added += 1
    return added


def apply_run_stats(state: dict, runs: dict[str, list], since: str) -> None:
    """Set each active entry's ``failed``, ``observed``, ``streak`` and ``variants``.

    ``runs`` maps run ID → [created_at, variant, listed]: every run in the
    window, plus every run an entry failed in (``listed`` is False for those
    not in the completed-scheduled list, e.g. still running or cancelled).
    Each scheduled run tests one ROCm image, so a test is measured only
    against runs of the variants it failed on: a rocm724-only failure is
    "failed 3 of 3 runs on rocm724", not "3 of 9 runs". A test's runs are
    counted from its first failing run, but not before ``since``. Runs newer
    than the newest failing run anywhere in the tracker are left out, because
    their analyses may not have arrived yet. ``first_seen`` moves back to the
    first failing run's date.
    """
    def created(r):
        return runs[r][0] if r in runs else ""

    known = [created(r) for e in state["active"].values() for r in e.get("fail_runs", []) if r in runs]
    horizon = max(known) if known else ""
    ordered = sorted((r for r, v in runs.items() if v[0] <= horizon), key=created)
    for e in state["active"].values():
        fails = {r for r in e.get("fail_runs", []) if r in runs and created(r) >= since}
        variants = sorted({runs[r][1] for r in fails if runs[r][1]})
        e["variants"] = variants
        if not fails:
            n = len(e.get("fail_runs", [])) or 1
            e["failed"], e["observed"], e["streak"] = n, n, 0
            continue
        first = min(created(r) for r in fails)
        window = [r for r in ordered
                  if created(r) >= first and (runs[r][2] or r in fails)
                  and (not variants or runs[r][1] in variants)]
        streak = 0
        for r in reversed(window):
            if r not in fails:
                break
            streak += 1
        e["failed"], e["observed"], e["streak"] = len(fails), len(window), streak
        e["first_seen"] = min(e.get("first_seen") or "9", first[:10])


def _archive_row(entry: dict) -> list:
    key = f"{entry.get('test_file', '')}::{entry.get('test_function', '')}"
    err = entry.get("error") or "—"
    if len(err) > 80:
        err = _truncate(err, 80)
    failed = entry.get("failed", len(entry.get("fail_runs", [])))
    return [key, entry.get("first_seen", ""), entry.get("last_seen", ""),
            failed, max(entry.get("observed", failed), failed), err]


def archive_quiet(state: dict, today: str, retention_days: int = RETENTION_DAYS) -> tuple[int, int]:
    """Archive failures quiet for over ``retention_days``; drop old archive rows.

    Returns (archived, dropped). Entries with an unparseable ``last_seen`` stay.
    """
    stale = [
        key for key, e in state["active"].items()
        if _days_between(e.get("last_seen", ""), today) > retention_days
    ]
    for key in stale:
        state["archive"].append(_archive_row(state["active"].pop(key)))
    before = len(state["archive"])
    state["archive"] = [
        a for a in state["archive"] if _days_between(a[2], today) <= ARCHIVE_KEEP_DAYS
    ]
    return len(stale), before - len(state["archive"])


_FIX_RE = re.compile(
    r"In-flight fix:[*\s]*✅[`*\s]*\[([^\]]+)\]\((https://github\.com/[^)\s]+/pull/\d+)\)"
)


_NO_FIX_RE = re.compile(r"In-flight fix:[*\s]*❌")


def fix_prs_by_job(analyses: list[dict]) -> dict[str, str]:
    """Map job ID → the in-flight fix PR its daily analysis found, as a link.

    A job whose analysis says ``In-flight fix: ❌`` maps to "", which clears
    an earlier fix PR; a job that says nothing is left out.
    """
    out: dict[str, str] = {}
    for ja in analyses:
        if not ja.get("job_id"):
            continue
        text = ja.get("analysis") or ""
        m = _FIX_RE.search(text)
        if m:
            out[str(ja["job_id"])] = f"[{m.group(1)}]({m.group(2)})"
        elif _NO_FIX_RE.search(text):
            out[str(ja["job_id"])] = ""
    return out


# ---------------------------------------------------------------------------
# 4. Rendering
# ---------------------------------------------------------------------------

def _one_line(text: str, limit: int = 110) -> str:
    flat = " ".join((text or "").split()).replace("|", "\\|")
    if len(flat) > limit:
        flat = _truncate(flat, limit)
    return flat or "—"


def _truncate(text: str, limit: int) -> str:
    # A cut inside an escaped "|" would leave a backslash escaping the cell pipe.
    return text[: limit - 1].rstrip().rstrip("\\") + "…"


def _days_between(start: str, end: str) -> int:
    try:
        d0 = datetime.strptime(start, "%Y-%m-%d")
        d1 = datetime.strptime(end, "%Y-%m-%d")
        return max((d1 - d0).days, 0)
    except (ValueError, TypeError):
        return 0


def classify(entry: dict, today: str) -> str:
    """``broken`` / ``flaky`` / ``new`` / ``fixed``, counted in runs (see render_body)."""
    if entry.get("last_seen") != today:
        return "fixed"
    if entry.get("streak", 0) >= 2:
        return "broken"
    if len(entry.get("fail_runs", [])) <= 1 and not entry.get("back_from"):
        return "new"
    return "flaky"


def _runs_text(failed: int, observed: int, variants: list[str] | None = None) -> str:
    on = f" on {', '.join(variants)}" if variants else ""
    return f"failed {failed} of {max(observed, failed)} runs{on}"


def _notes_cell(entry: dict, today: str) -> str:
    kind = classify(entry, today)
    failed = entry.get("failed") or len(entry.get("fail_runs", [])) or 1
    streak = entry.get("streak", 0)
    if kind == "broken" and streak < failed:
        kind = f"broken, last {streak} runs in a row"
    txt = f"{kind} · {_runs_text(failed, entry.get('observed', failed), entry.get('variants'))}"
    if entry.get("back_from"):
        txt += f"; failing again, the failure before was on {entry['back_from']}"
    return txt


def _test_cell(test_file: str, test_function: str) -> str:
    # The file name alone, like sgl-project/sglang#17050; the job log has the path.
    name = test_file or "—"
    if (test_function and ": " not in name) or name.endswith(".py"):  # a path, not a step descriptor
        name = name.rsplit("/", 1)[-1]
    if test_function:
        name += f"::{test_function}"
    return f"`{name}`".replace("|", "\\|")  # a pipe in a parametrized name would end the cell


def _job_cell(entry: dict) -> str:
    url, name = entry.get("job_url") or "", (entry.get("job_name") or "").replace("|", "\\|")
    if url:
        return f"[{name or 'job'}]({url})"
    return name or "—"


def _render_row(entry: dict, today: str) -> str:
    detail = f"[Detail]({entry['detail_url']})" if entry.get("detail_url") else "—"
    return (
        f"| {entry.get('first_seen', '?')} "
        f"| {_test_cell(entry.get('test_file', ''), entry.get('test_function', ''))} "
        f"| {_job_cell(entry)} | {entry.get('error') or '—'} "
        f"| {_notes_cell(entry, today)} | {entry.get('fix_pr') or '-'} | {detail} |"
    )


def _by_file(items: list, file_of) -> list[list]:
    """*items* grouped by test file, keeping the order in which each file first appears."""
    groups: dict[str, list] = {}
    for item in items:
        groups.setdefault(file_of(item), []).append(item)
    return list(groups.values())


_PARAMS_RE = re.compile(r"([\w.]+)\[.*\]")


def _test_of(test_file: str, test_function: str) -> tuple[str, str]:
    """A failure's test without its parameters (``test_x[a]`` is ``test_x``). The CI ledger keeps
    each parameter of a test as a failure of its own (each has its own history), as it ran; the
    counts show the test once. A failure outside a test is named by its cause, such as
    ``DistBackendError: [Rank _] …``, which stays whole."""
    m = _PARAMS_RE.fullmatch(test_function or "")
    return test_file, m.group(1) if m else (test_function or "")


def _count_tests(entries: list[dict], today: str) -> dict[str, int]:
    """How many tests (``_test_of()``) are in each state, a test in its worst parameter's."""
    worst: dict[tuple[str, str], str] = {}
    for e in entries:
        kind, test = classify(e, today), _test_of(e.get("test_file", ""), e.get("test_function", ""))
        if test not in worst or _KIND_ORDER.get(kind, 9) < _KIND_ORDER.get(worst[test], 9):
            worst[test] = kind
    return {k: sum(1 for v in worst.values() if v == k) for k in {*_KIND_ORDER, *worst.values()}}


def _failures(n: int) -> str:
    return f"{n} failure{'s' * (n != 1)}"


def _render_file_row(entries: list[dict], today: str) -> str:
    """One row for the failing tests of one file, as in sgl-project/sglang#17050.

    One cause often fails every test of a file, and a row per test filled the body
    (sgl-project/sglang#45847, 2026-12-06). The row is the worst test's (broken before flaky
    before new, then the most failed runs), with the oldest Broken since, how many tests are
    in each state (the parameters of one test count once, ``_count_tests()``), and every fix PR.
    A failure is a test, or a file that failed as a whole. Files are grouped by the name the row
    shows; a file whose failures are the parameters of one test names that test.
    """
    if len(entries) == 1:
        return _render_row(entries[0], today)
    worst = min(entries, key=lambda e: (_KIND_ORDER[classify(e, today)],
                                        -(e.get("failed") or len(e.get("fail_runs", [])))))
    kinds = _count_tests(entries, today)
    states = ", ".join(f"{kinds[k]} {k}" for k in _KIND_ORDER if kinds.get(k))
    tests = {_test_of(e.get("test_file", ""), e.get("test_function", "")) for e in entries}
    error = (worst.get("error") or "—") + (
        " (the others' errors differ)" if len({e.get("error") for e in entries}) > 1 else "")
    fixes = list(dict.fromkeys(e["fix_pr"] for e in entries if e.get("fix_pr")))
    detail = f"[Detail]({worst['detail_url']})" if worst.get("detail_url") else "—"
    one = next(iter(tests))[1] if len(tests) == 1 else ""
    return (
        f"| {min(e.get('first_seen') or '?' for e in entries)} "
        f"| {_test_cell(worst.get('test_file', ''), one)} ({_failures(len(tests))}: {states}) "
        f"| {_job_cell(worst)} | {error} "
        f"| worst: {_notes_cell(worst, today)} | {', '.join(fixes) or '-'} | {detail} |"
    )


_TABLE_HEADER = (
    "| Broken since | Test | Latest failing job | Error | Notes "
    "| Fix PR (from AI analysis, may be wrong) | Detail |\n"
    "|------|------|---------|-------|-------|--------|-------|"
)

_FIXED_HEADER = (
    "| Last failed | Issue | Fix PR (from AI analysis, may be wrong) |\n"
    "|------|-------|-----|"
)

_KIND_ORDER = {"broken": 0, "flaky": 1, "new": 2}

CI_FAILURE_MONITOR_URL = (
    "https://github.com/sgl-project/sglang/actions/workflows/ci-failure-monitor.yml"
)
NIGHTLY_DASHBOARD_URL = "https://amdsgl.github.io/sglang-ci/nightly-ci/"


def _state_blob(state: dict) -> str:
    # zlib + base64 is about a sixth of the JSON, which with one row per failure filled the
    # body on a day of 200 failures (sgl-project/sglang#45847, 2026-12-06). base64 cannot
    # close the HTML comment that holds it.
    raw = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    blob = STATE_ZLIB + base64.b64encode(zlib.compress(raw, 9)).decode("ascii")
    return f"{STATE_PREFIX}\n{blob}\n{STATE_SUFFIX}"


def render_body(
    workflow: str,
    display: str,
    state: dict,
    snapshot_utc: str,
    bot_daily_url: str,
) -> str:
    """Render one workflow's Failure Tracker body, laid out like sgl-project/sglang#17050."""
    today = snapshot_utc.split(" ")[0]
    entries = list(state["active"].values())
    failing = [e for e in entries if e.get("last_seen") == today]
    # Newest failures first.
    failing.sort(key=lambda e: (e.get("first_seen", ""), e.get("test_file", ""),
                                e.get("test_function", "")), reverse=True)
    counts = _count_tests(failing, today)

    # Quiet active entries and the archive share one compact list, newest first.
    fixed = [
        (e.get("last_seen", ""), e.get("test_file", ""), e.get("test_function", ""),
         e.get("first_seen", ""), e.get("failed") or len(e.get("fail_runs", [])) or 1,
         e.get("observed", 0), e.get("error") or "—", e.get("fix_pr") or "-")
        for e in entries if e.get("last_seen") != today
    ]
    for key, first, last, failed, observed, err in state["archive"]:
        tf, _, fn = key.partition("::")
        fixed.append((last, tf, fn, first, failed, observed, err, "-"))
    fixed.sort(key=lambda f: (f[0], f[1], f[2]), reverse=True)
    # A test some parameter of which still fails is not one that no longer fails.
    still = {_test_of(e.get("test_file", ""), e.get("test_function", "")) for e in failing}
    fixed = [f for f in fixed if _test_of(f[1], f[2]) not in still]
    quiet = len({_test_of(f[1], f[2]) for f in fixed})

    lines = [
        BODY_START,
        _state_blob(state),
        f"# [Failure Tracker] {display}",
        "",
        f"This issue tracks test failures in the scheduled `{workflow}` runs on `main`, "
        "kept up to date by amd-bot. A failure keeps its **Broken since** date for as "
        "long as it keeps failing.",
        "",
        f"**Last auto-update:** {snapshot_utc} — {counts['broken']} broken, "
        f"{counts['flaky']} flaky, {counts['new']} new, {quiet} no longer failing",
        "",
        "## Quick Links",
        "",
        f"- **[Daily report]({bot_daily_url})** - today's failures, with their errors, "
        "suspected commits and in-flight fixes",
        f"- **[CI Failure Monitor]({CI_FAILURE_MONITOR_URL})** - sglang's own "
        "failure-streak report across backends",
        f"- **[Nightly CI dashboard]({NIGHTLY_DASHBOARD_URL})** - AMD nightly CI "
        "results and trends",
        "",
        "---",
        "",
        "## Currently failing",
        "",
    ]
    if failing:
        rows = _by_file(failing, lambda e: _test_cell(e.get("test_file", ""), ""))
        # Newest first, by the Broken since each row shows.
        rows.sort(key=lambda g: min(e.get("first_seen") or "?" for e in g), reverse=True)
        lines += [_TABLE_HEADER] + [_render_file_row(g, today) for g in rows] + [""]
    else:
        lines += [f"_No `{workflow}` failures in the latest scan._", ""]
    lines += [
        "**Notes:** *broken* = failed in the latest runs one after another; *flaky* = "
        "failed again, but not in every run; *new* = failed in one run so far. "
        "\"Failed 5 of 12 runs on rocm724\" counts the completed scheduled runs on `main` "
        f"since the first failing one (at most {RUN_WINDOW_DAYS} days back), among runs of "
        "the ROCm images it failed on (each "
        "scheduled run tests one image). A test can fail in a different job each time "
        "(suites are re-partitioned), so runs, not jobs, are counted. A file with several "
        "failures has one row: its worst one's (job, error, run counts and **Detail**), "
        "with the oldest date and the number of failures in each state; the daily report "
        "has the others. The counts above and below are failing tests, not rows: the "
        "parameters of one test count once.",
        "",
        "---",
        "",
    ]
    if fixed:
        lines += [
            "<details>",
            f"<summary><h2>No longer failing ({quiet}, click to expand)</h2></summary>",
            "",
            f"Not seen in the latest scan: fixed, or not run again. After {RETENTION_DAYS} "
            f"quiet days a failure is kept here in short form for {ARCHIVE_KEEP_DAYS} days.",
            "",
            _FIXED_HEADER,
        ]
        # One line per file: its tests' newest failure (the list is newest first).
        for group in _by_file(fixed, lambda f: _test_cell(f[1], "")):
            last, tf, fn, first, failed, observed, err, fix = group[0]
            err = _truncate(err, 70) if len(err) > 70 else err
            if len(group) == 1:
                runs = f"{_runs_text(failed, observed)} since {first}" if observed else f"since {first}"
                lines.append(f"| {last} | {_test_cell(tf, fn)} — {err} ({runs}) | {fix} |")
                continue
            fixes = list(dict.fromkeys(f[7] for f in group if f[7] != "-"))
            tests = {_test_of(f[1], f[2]) for f in group}
            one = next(iter(tests))[1] if len(tests) == 1 else ""
            lines.append(f"| {last} | {_test_cell(tf, one)} ({_failures(len(tests))}) — {err} "
                         f"(since {min(f[3] for f in group)}) | {', '.join(fixes) or '-'} |")
        lines += ["", "</details>", ""]

    lines += [f"*Auto-generated by amd-bot · {snapshot_utc}*", BODY_END]
    return "\n".join(lines)


def render_bounded_body(
    workflow: str,
    display: str,
    state: dict,
    snapshot_utc: str,
    bot_daily_url: str,
    max_bytes: int = MAX_BODY_BYTES,
) -> tuple[str, int]:
    """Render the body within ``max_bytes``.

    Over budget, the oldest archived entries are dropped first; once the
    archive is empty, the oldest quiet entries are archived (and so become
    droppable). Mutates ``state`` and returns the body and how many entries
    were dropped. Raises ``ValueError`` if today's failures alone do not fit.
    """
    today = snapshot_utc.split(" ")[0]
    dropped = 0
    while True:
        body = render_body(workflow, display, state, snapshot_utc, bot_daily_url)
        size = len(body.encode("utf-8"))
        if size <= max_bytes:
            return body, dropped
        # An entry is a few hundred bytes: shed in batches, not one per render.
        batch = max(1, (size - max_bytes) // 300)
        if state["archive"]:
            state["archive"].sort(key=lambda a: (a[2], a[1]))
            n = min(batch, len(state["archive"]))
            del state["archive"][:n]
            dropped += n
            continue
        quiet = sorted(
            (k for k, e in state["active"].items() if e.get("last_seen") != today),
            key=lambda k: (state["active"][k].get("last_seen", ""),
                           state["active"][k].get("first_seen", "")),
        )
        if not quiet:
            raise ValueError(
                f"tracker body is {size} bytes with only today's failures "
                f"(budget {max_bytes})"
            )
        for key in quiet[:batch]:
            state["archive"].append(_archive_row(state["active"].pop(key)))


# ---------------------------------------------------------------------------
# 5. Upstream issue find / create / update (per workflow)
# ---------------------------------------------------------------------------

def find_tracker_issue(token: str, title: str, repo: str = REPO, label: str = TRACKER_LABEL) -> int | None:
    """Find an open issue with EXACTLY this title on *repo* (the upstream repo).

    Lists the labelled issues first: the search index can lag or miss, and on
    2026-10-22 two ticks in a row found nothing and created duplicates. Search
    stays as a fallback for an issue that lost its label (or a legacy title).
    If several match, the oldest one wins.
    """
    found: dict[int, dict] = {}
    resp = gh_get(
        f"https://api.github.com/repos/{repo}/issues",
        headers=gh_headers(token),
        params={"labels": label, "state": "open", "per_page": 100},
    )
    resp.raise_for_status()
    for item in resp.json():
        if "pull_request" not in item:
            found[item["number"]] = item
    if not any(i.get("title") == title for i in found.values()):
        q = f'repo:{repo} is:issue is:open in:title "{title}"'
        resp = gh_get(
            "https://api.github.com/search/issues",
            headers=gh_headers(token), params={"q": q, "per_page": 20},
        )
        resp.raise_for_status()
        for item in resp.json().get("items", []):
            found[item["number"]] = item
    matches = [
        i for i in found.values()
        if i.get("title") == title and i.get("state", "open") == "open"
    ]
    if not matches:
        return None
    # The oldest wins: a stable choice, unlike updated_at, which any comment
    # on a stale duplicate would change.
    matches.sort(key=lambda i: i["number"])
    if len(matches) > 1:
        log.warning(
            "Several open issues titled %r: %s; using #%d",
            title, ", ".join(f"#{i['number']}" for i in matches), matches[0]["number"],
        )
    return matches[0]["number"]


def _rename_issue(token: str, issue_num: int, title: str, repo: str = REPO) -> None:
    resp = requests.patch(
        f"https://api.github.com/repos/{repo}/issues/{issue_num}",
        headers=gh_headers(token), json={"title": title}, timeout=GH_TIMEOUT,
    )
    resp.raise_for_status()


def find_or_create_tracker_issue(token: str, cfg: dict, repo: str = REPO, label: str = TRACKER_LABEL) -> int:
    """Find this workflow's tracker issue on *repo* (migrating legacy titles) or create it."""
    title, display = cfg["title"], cfg["display"]
    existing = find_tracker_issue(token, title, repo, label)
    if existing is not None:
        return existing
    # Migrate an issue that exists under an older title rather than duplicating.
    for legacy in cfg.get("legacy_titles", []):
        found = find_tracker_issue(token, legacy, repo, label)
        if found is not None:
            log.info("Migrating tracker issue #%d title → %r", found, title)
            try:
                _rename_issue(token, found, title, repo)
            except Exception as exc:
                log.warning("Could not rename issue #%d (%s); using as-is", found, exc)
            return found
    placeholder = (
        f"{BODY_START}\n{STATE_PREFIX}\n{{}}\n{STATE_SUFFIX}\n"
        f"# {display} — Failure Tracker\n\n"
        f"_Initializing… the first scan will populate this tracker._\n{BODY_END}\n"
    )
    issue = create_github_issue(token, title, placeholder, labels=[label], repo=repo)
    log.info("Created tracker issue %s#%d (%s)", repo, issue["number"], display)
    return issue["number"]


def scheduled_runs(token: str, workflow: str, since: str) -> list[tuple[str, str]]:
    """Completed scheduled runs of ``workflow`` on ``main`` since ``since``, as (id, created_at).

    Cancelled runs are left out; a re-run keeps its run ID and creation time.
    """
    out: list[tuple[str, str]] = []
    page = 1
    while True:
        resp = gh_get(
            f"https://api.github.com/repos/{REPO}/actions/workflows/{workflow}/runs",
            headers=gh_headers(token),
            params={"event": "schedule", "branch": "main", "status": "completed",
                    "created": f">={since}", "per_page": 100, "page": page},
        )
        resp.raise_for_status()
        batch = resp.json().get("workflow_runs", [])
        out += [(str(r["id"]), r["created_at"]) for r in batch
                if r.get("conclusion") in ("success", "failure")]
        if len(batch) < 100:
            return out
        page += 1


_VARIANT_RE = re.compile(r"\((rocm\w+)")
# How far back run counts reach; older failing runs are not counted.
RUN_WINDOW_DAYS = 45


def _run_variant(token: str, run_id: str) -> str:
    resp = gh_get(
        f"https://api.github.com/repos/{REPO}/actions/runs/{run_id}/jobs",
        headers=gh_headers(token), params={"per_page": 30},
    )
    resp.raise_for_status()
    names = " ".join(j.get("name") or "" for j in resp.json().get("jobs", []))
    m = _VARIANT_RE.search(names)
    return m.group(1) if m else ""


def collect_runs(token: str, state: dict, completed: list[tuple[str, str]]) -> dict[str, list]:
    """Every run the counts need, as run ID → [created_at, variant, listed].

    ``completed`` are the completed scheduled runs in the window. Runs some
    entry failed in but that are not listed (still running, cancelled, or
    older than the window) are fetched once. Each run's ROCm variant is read
    from its job names. Finished runs are cached in ``state["runs"]`` as
    [created_at, variant], so later ticks only look up new runs; the cache
    keeps only the runs still needed.
    """
    cache = state.get("runs", {})
    listed = dict(completed)
    referenced = {r for e in state["active"].values() for r in e.get("fail_runs", [])}
    out: dict[str, list] = {}
    keep: dict[str, list] = {}
    for run_id in set(listed) | referenced:
        if run_id in cache:
            made, variant = cache[run_id]
            done = True
        elif run_id in listed:
            made, variant, done = listed[run_id], _run_variant(token, run_id), True
        else:
            resp = gh_get(f"https://api.github.com/repos/{REPO}/actions/runs/{run_id}",
                          headers=gh_headers(token))
            if resp.status_code == 404:
                continue
            resp.raise_for_status()
            run = resp.json()
            made, variant = run["created_at"], _run_variant(token, run_id)
            done = run.get("status") == "completed"
        out[run_id] = [made, variant, run_id in listed]
        if done:
            keep[run_id] = [made, variant]
    state["runs"] = keep
    return out


def _runs_since(today: str) -> str:
    start = datetime.strptime(today, "%Y-%m-%d") - timedelta(days=RUN_WINDOW_DAYS)
    return start.strftime("%Y-%m-%d")


_DAILY_TITLE = "[CI Monitor] Daily Report - "


def backfill_runs(token: str, bot_repo: str, state: dict, workflow: str) -> int:
    """Rebuild ``fail_runs`` once for entries stored before runs were counted.

    Reads the Failed Tests tables of every daily issue since the earliest such
    entry's first_seen. Returns how many (test, run) pairs were found.
    """
    old = [e for e in state["active"].values() if "fail_runs" not in e]
    if not old:
        return 0
    since = min((e.get("first_seen") or "9") for e in old)
    added = 0
    page = 1
    while True:
        resp = gh_get(
            f"https://api.github.com/repos/{bot_repo}/issues",
            headers=gh_headers(token),
            params={"labels": "ci-monitor", "state": "all", "per_page": 100, "page": page},
        )
        resp.raise_for_status()
        batch = resp.json()
        for issue in batch:
            title = issue.get("title") or ""
            if title.startswith(_DAILY_TITLE) and title[len(_DAILY_TITLE):] >= since:
                analyses = collect_tracked_analyses(token, bot_repo, issue["number"]).get(workflow, [])
                added += record_table_runs(state, analyses)
        if len(batch) < 100:
            break
        page += 1
    for e in old:
        e.setdefault("fail_runs", [])
        run_id = _run_id(e.get("job_url") or "")
        if run_id and run_id not in e["fail_runs"]:
            e["fail_runs"].append(run_id)
    log.info("[%s] backfilled %d failing runs for %d entries since %s",
             workflow, added, len(old), since)
    return added


def update_one_workflow(
    token: str,
    workflow: str,
    cfg: dict,
    bot_repo: str,
    daily_issue_num: int | None,
    rows: list[dict],
    snapshot_utc: str,
    analyses: list[dict] | None = None,
) -> int | None:
    """Merge one workflow's failures into its own upstream tracker issue."""
    today = snapshot_utc.split(" ")[0]
    detail_base = ""
    bot_daily_url = f"https://github.com/{bot_repo}"
    if bot_repo and daily_issue_num:
        bot_daily_url = f"https://github.com/{bot_repo}/issues/{daily_issue_num}"
        detail_base = f"{bot_daily_url}#job-"

    issue_num = find_or_create_tracker_issue(token, cfg)
    issue = get_issue(token, REPO, issue_num)
    state = load_state(issue.get("body", ""))
    if needs_backfill(state):
        backfill_runs(token, bot_repo, state, workflow)
    state = merge_state(state, rows, today, detail_base)
    record_table_runs(state, analyses or [])
    state.pop("source", None)  # the next ledger run merges every day it keeps again
    return _publish(token, REPO, issue_num, issue, workflow, cfg, state, snapshot_utc, bot_daily_url, len(rows))


def _publish(token: str, repo: str, issue_num: int, issue: dict, workflow: str, cfg: dict, state: dict,
             snapshot_utc: str, bot_daily_url: str, scanned: int, write_token: str = "") -> int:
    """Count the runs (read from sglang with *token*), archive, render within the size budget and
    write the tracker issue *issue_num* of *repo* (with *write_token*, else *token*), checking that
    GitHub saved it."""
    today = snapshot_utc.split(" ")[0]
    write_token = write_token or token
    try:
        since = _runs_since(today)
        runs = collect_runs(token, state, scheduled_runs(token, workflow, since))
        apply_run_stats(state, runs, since)
    except Exception as exc:  # the counts wait for the next tick; the rows still update
        log.warning("[%s] could not list scheduled runs (%s); run counts not refreshed",
                    workflow, exc)
    archived, expired = archive_quiet(state, today)

    new_body, dropped = render_bounded_body(
        workflow, cfg["display"], state, snapshot_utc, bot_daily_url,
    )
    if archived or expired or dropped:
        log.info(
            "[%s] archived %d entries quiet over %d days; dropped %d archived over "
            "%d days and %d more to fit %d bytes",
            workflow, archived, RETENTION_DAYS, expired, ARCHIVE_KEEP_DAYS,
            dropped, MAX_BODY_BYTES,
        )
    if new_body.strip() == (issue.get("body") or "").strip():
        log.info("[%s] tracker #%d unchanged; skipping PATCH", workflow, issue_num)
        return issue_num
    update_issue_body(write_token, repo, issue_num, new_body)
    # A 2xx PATCH is not proof the body was saved (see MAX_BODY_BYTES). Read
    # back twice before failing, in case the first read hits a lagging replica.
    for delay in (0, READ_BACK_DELAY_SECS):
        time.sleep(delay)
        saved = (get_issue(write_token, repo, issue_num).get("body") or "").strip()
        if saved == new_body.strip():
            break
    else:
        raise RuntimeError(
            f"tracker #{issue_num} body was not saved "
            f"({len(new_body.encode('utf-8'))} bytes sent, {len(saved.encode('utf-8'))} read back)"
        )
    log.info(
        "[%s] updated tracker #%d (%d active, %d archived, %d failing this scan)",
        workflow, issue_num, len(state["active"]), len(state["archive"]), scanned,
    )
    return issue_num


# ---------------------------------------------------------------------------
# 6. Content collection + agent extraction
# ---------------------------------------------------------------------------

def collect_tracked_analyses(
    token: str, bot_repo: str, issue_num: int,
) -> dict[str, list[dict]]:
    """Recover per-job analyses for the tracked workflows from the daily issue."""
    comments = get_issue_comments(token, bot_repo, issue_num)
    out: dict[str, list[dict]] = {}
    for wf in TRACKED_WORKFLOWS:
        main, overflow = find_workflow_comment_parts(comments, wf)
        if not main:
            out[wf] = []
            continue
        combined = main["body"] + "\n" + "\n".join(c["body"] for c in overflow)
        out[wf] = parse_job_analyses_from_comment(combined)
    return out


def _build_agent_context(wf_analyses: dict[str, list[dict]]) -> str:
    blocks: list[str] = []
    for wf, analyses in wf_analyses.items():
        blocks.append(f"# Workflow: {wf}")
        if not analyses:
            blocks.append("_(no failures in today's daily issue)_\n")
            continue
        for ja in analyses:
            blocks.append(
                f"## Job: {ja.get('job_name', '?')}\n"
                f"Workflow: {wf}\n"
                f"Job ID: {ja.get('job_id', '?')}\n"
                f"Run URL: {ja.get('run_url', '?')}\n"
                f"Started: {ja.get('started_at', '?')}\n\n"
                f"{(ja.get('analysis') or '').strip()}\n"
            )
    return "\n\n---\n\n".join(blocks)


def _build_agent_prompt(workflows: list[str]) -> str:
    return (
        "Task: Failure Tracker Data\n"
        f"Workflows: {', '.join(workflows)}\n"
        "Per-workflow per-job analyses: .ci-context/failure-tracker-analyses.md\n"
        "Source: current directory\n"
        "GitHub API token: $GH_PAT"
    )


def run_agent_extraction(
    wf_analyses: dict[str, list[dict]],
) -> list[dict] | None:
    """Run the dedicated small agent task that emits the tracker JSON."""
    if not claude_code_available():
        log.info("Claude Code CLI unavailable; agent extraction skipped")
        return None
    try:
        repo_path = ensure_sglang_repo()
    except Exception as exc:
        log.warning("Could not prepare sglang repo (%s); agent extraction skipped", exc)
        return None
    prompt = _build_agent_prompt(list(wf_analyses.keys()))
    try:
        out = claude_code_analyze(
            prompt=prompt,
            work_dir=repo_path,
            context_files={"failure-tracker-analyses.md": _build_agent_context(wf_analyses)},
            max_turns=int(os.environ.get("TRACKER_AGENT_MAX_TURNS", "80")),
            timeout_secs=int(os.environ.get("TRACKER_AGENT_TIMEOUT_SECS", "1800")),
        )
    except Exception as exc:
        log.warning("Agent extraction failed (%s)", exc)
        return None
    return extract_tracker_rows(out)


# ---------------------------------------------------------------------------
# 7. Orchestrator
# ---------------------------------------------------------------------------

def update_trackers(
    token: str,
    bot_repo: str,
    date_str: str | None = None,
    use_agent: bool = True,
) -> dict[str, int | None]:
    """Update every tracked workflow's Failure Tracker from today's daily issue.

    Runs ONCE (from the ci-monitor ``finalize`` job) after the matrix
    completes. Content is found by the dedicated agent task (with a
    deterministic fallback); state/persistence is owned here.
    """
    date_str = date_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    snapshot_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    issue_num = find_daily_issue(token, bot_repo, date_str)
    if not issue_num:
        log.info("No daily issue for %s; nothing to track", date_str)
        return {}

    wf_analyses = collect_tracked_analyses(token, bot_repo, issue_num)
    total = sum(len(v) for v in wf_analyses.values())
    log.info(
        "Tracking %d workflow(s); %d per-job analyses recovered from issue #%d",
        len(TRACKED_WORKFLOWS), total, issue_num,
    )

    rows: list[dict] | None = None
    if use_agent and total > 0:
        rows = run_agent_extraction(wf_analyses)
    if rows is None:
        if total > 0:
            log.info("Falling back to deterministic extraction")
        rows = []
        for wf, analyses in wf_analyses.items():
            rows.extend(deterministic_rows(wf, analyses))

    by_wf: dict[str, list[dict]] = {wf: [] for wf in TRACKED_WORKFLOWS}
    for r in rows:
        wf = (r.get("workflow") or "").strip()
        if wf in by_wf:
            by_wf[wf].append(r)
        elif len(TRACKED_WORKFLOWS) == 1:
            # Single tracked workflow: tolerate a missing/blank workflow tag.
            by_wf[next(iter(TRACKED_WORKFLOWS))].append(r)

    # The fix PR and job name come from the job's own analysis, by code, not the agent.
    for wf, wf_rows in by_wf.items():
        fixes = fix_prs_by_job(wf_analyses.get(wf, []))
        names = {str(ja.get("job_id")): ja.get("job_name") or "" for ja in wf_analyses.get(wf, [])}
        for r in wf_rows:
            r["job_name"] = names.get(str(r.get("job_id")), "")
            fix = fixes.get(str(r.get("job_id")))
            if fix is not None:
                r["fix_pr"] = fix

    results: dict[str, int | None] = {}
    for wf, cfg in TRACKED_WORKFLOWS.items():
        try:
            results[wf] = update_one_workflow(
                token, wf, cfg, bot_repo, issue_num, by_wf[wf], snapshot_utc,
                analyses=wf_analyses.get(wf, []),
            )
        except Exception as exc:
            log.error("[%s] tracker update failed (%s)", wf, exc)
            results[wf] = None
    return results


# ---------------------------------------------------------------------------
# 7. The tracker from the CI ledger, in a shadow issue of the bot repo
# ---------------------------------------------------------------------------

def _job_descriptor(rec: dict, what: str) -> str:
    """A job-level failure as a tracker names a failure outside a test: ``step: <the step that
    failed>``, ``runner lost`` (``during <step>`` when one is known: a runner that went away fails
    none, one shut down cancels its step), or how else the job ended (``timed out in <step>``,
    ``cancelled`` while it waited for a runner); *what* is the ledger's ``job_level``."""
    err = rec.get("error") or {}
    steps = err.get("steps") or (rec.get("ended") or {}).get("steps") or []
    step = what[len("step "):] if what.startswith("step ") else (steps[-1] if steps else "")
    if "runner lost" in (what.replace("-", " "), err.get("infra")):
        return canonical_test(f"{_LOST_PREFIX}{step}" if step else "runner lost", "")[0]
    if what.startswith("step "):
        return canonical_test(f"step: {step}", "")[0]
    # Another end (a time limit, a cancel, an infrastructure failure), as the ledger keys it apart.
    return what.replace("-", " ") + (f" in {step}" if step else "")


def _plain(text: str) -> str:
    """Log text, which a PR can write: no mention, and no HTML comment that would hide the rest of
    the body (as ``ledger_render._cell()``)."""
    return (text or "").replace("@", "@\u200b").replace("<!--", "&lt;!--").replace("-->", "--&gt;")


def _tracked_failures(recs: list[dict], workflow: str):
    """(job record, ledger incident key, its facts) of each failure the ledger read from the logs of
    *workflow*'s scheduled runs on main (``ledger.incident_keys()``), oldest job first."""
    import ledger
    for rec in sorted(recs, key=lambda r: (r.get("completed_at") or "", r.get("job_id") or 0)):
        if (rec.get("repo"), rec.get("workflow"), rec.get("event")) == (REPO, workflow, "schedule") and not rec.get("pr"):
            for key, f in ledger.incident_keys(rec):
                yield rec, key, f


def _fix_link(fix: dict | None) -> str:
    """A fix PR as a tracker links one; ⚠️ before one the ledger found by its files that no agent named."""
    if not fix:
        return ""
    repo, n = fix["repo"], fix["number"]
    link = f"[{'' if repo == REPO else repo}#{n}](https://github.com/{repo}/pull/{n})"
    return f"{_LEAD}{link}" if fix.get("by") == "code" else link


def ledger_rows(recs: list[dict], workflow: str, fixes: dict, now: datetime) -> list[dict]:
    """The tracker's rows from the CI ledger's job records (``_tracked_failures()``: a test, a file
    that failed as a whole, or the job itself), with its problem's display ID as the cluster and
    the fix PR the daily summary shows for it (*fixes*, ``ledger_fixes()``), each with the ``day``
    it is merged on: today when its job ended in the last ``WINDOW_HOURS``, as the per-job analyses
    look back that far (a failure of yesterday evening still fails after midnight), else the day
    it ended. Every failing job is a row, so no run needs to be added from the analyses' tables."""
    import ledger
    from ledger_render import WINDOW_HOURS
    today, recent = f"{now:%Y-%m-%d}", f"{now - timedelta(hours=WINDOW_HOURS):%Y-%m-%dT%H:%M:%SZ}"
    rows = []
    for rec, key, f in _tracked_failures(recs, workflow):
        job_level = not (f["file"] or f["name"])
        what = (f.get("job_level") or "") if job_level else ""
        # A job that ended for its infrastructure, a time limit (a step's own: the ledger's test) or a
        # lost runner says so.
        err = rec.get("error") or {}
        hung = "timed out" if re.search(r"\btimed out\b", err.get("excerpt") or "") else ""
        reason = (err.get("infra") or hung or ("" if what.startswith("step ") else what)) if job_level else ""
        rid, fix, noted = fixes.get(key, ("", None, False))
        rows.append({
            "workflow": workflow, "day": today if (rec.get("completed_at") or "") >= recent else (rec.get("completed_at") or "")[:10],
            # A job-level failure is its suite's, by its cause (its ledger key's exception signature), as
            # the ledger keeps it: two suites' crashes, or one suite's two causes, are two failures, each
            # broken since its own first run.
            "test_file": _plain(f["file"]) or (f"{ledger.job_base(rec.get('name') or '')}: {_job_descriptor(rec, what)}" if job_level else ""),
            "test_function": _plain(f["name"] or (key.split("::", 3)[3] if job_level and key.count("::") >= 3 else "")),
            "error": _plain(": ".join(x for x in (reason, f["error"]) if x)),
            "cluster": rid, "job_url": rec.get("url") or "", "job_id": rec.get("job_id"), "job_name": _plain(rec.get("name") or ""),
            # No fix where the problem has no notes yet is no word on it: the fix PR the tracker had stays.
            **({"fix_pr": _fix_link(fix)} if fix or noted else {}),
        })
    return rows


def ledger_fixes(token: str, store, now: datetime, keys: set[str], recs: list[dict]) -> dict[str, tuple[str, dict | None, bool]]:
    """The display ID of each ledger incident key in *keys*, the fix PR the daily summary shows for
    its problem (``ledger_render._fix()``: the one the agent named, checked by code, else a possible
    one the ledger found) and whether the problem has notes yet (with none, no fix says there is
    none). Only the problems that hold *keys* are looked up: each fix's
    PR state is a request. The runs are not read: only a problem's kind needs them; the jobs are
    *recs*, the summary's ``JOBS_DAYS`` of them."""
    import ledger_render as lr
    state, notes = store.get("problems.json")[0], store.get("notes.json")[0] or {}
    cut = f"{now - timedelta(days=lr.JOBS_DAYS - 1):%Y-%m-%d}"
    jobs = {int(r["job_id"]): r for r in recs if (r.get("completed_at") or "")[:10] >= cut}
    prs, pnotes, out = lr.pr_state_reader(token), notes.get("problems") or {}, {}
    for v in lr.views(state or {"incidents": {}, "problems": {}}, jobs, now):
        if keys & set(v["incident_keys"]):
            fix, _ = lr._fix(v, pnotes.get(v["id"]) or {}, prs)
            out.update((k, (v["id"], fix, v["id"] in pnotes)) for k in v["incident_keys"])
    return out


def adopt_history(state: dict, before: set[str], named: set[str]) -> int:
    """At a tracker's first run from the ledger: a failure the analyses named otherwise (in
    *before*, not among the ledger's names *named*), a path without its ``python/sglang/`` or a test
    without its parameters, gives its history to the one test of the ledger's it names: its Broken
    since where earlier (as it began), its failing runs, and its fix PR where the ledger's has none.
    Then it gives way. Only where it names one test of the ledger's, which failed as late, and
    within the quiet days that archive a failure: else it stays, to go quiet (each parameter of a
    test is its own failure). A failure outside a test is no one test. Returns how many gave way."""
    def parts(path: str) -> list[str]:
        return [p for p in path.split("/") if p]

    def same(old: dict, new: dict) -> bool:
        a, b = parts(old.get("test_file") or ""), parts(new.get("test_file") or "")
        fn = new.get("test_function") or ""
        return bool(a) and a[-1].endswith(".py") and b[-len(a):] == a and (old.get("test_function") or "") in (fn, fn.split("[")[0])
    active, taken = state["active"], 0
    for ok, o in [(k, e) for k, e in active.items() if k in before and k not in named]:
        mine = [active[k] for k in named if k in active and same(o, active[k])]
        if len(mine) != 1 or (o.get("last_seen") or "") > (mine[0].get("last_seen") or "") \
                or _days_between(o.get("last_seen") or "", mine[0].get("first_seen") or "") > RETENTION_DAYS:
            continue
        e = mine[0]
        if (o.get("first_seen") or "9") < (e.get("first_seen") or "9"):
            e["first_seen"] = o["first_seen"]
            e.pop("back_from", None)
            if o.get("back_from"):
                e["back_from"] = o["back_from"]
        e["fail_runs"] = sorted(set(e.get("fail_runs", [])) | set(o.get("fail_runs", [])))
        if not e.get("fix_pr") and o.get("fix_pr"):
            e["fix_pr"] = o["fix_pr"]
        del active[ok]
        taken += 1
    return taken


_ANCHOR_RE = re.compile(r'<a id="job-(\d+)"></a>')


def _job_anchors(token: str, bot_repo: str, issue: int) -> set[int] | None:
    """The jobs whose block the daily issue holds (``<a id="job-…">``), or None when its comments
    cannot be read: then no link is changed."""
    try:
        return {int(j) for c in get_issue_comments(token, bot_repo, issue) for j in _ANCHOR_RE.findall(c.get("body") or "")}
    except Exception as exc:
        log.warning("Could not read the daily issue's job blocks (%s); Detail links stay as they were", exc)
        return None


def update_ledger_trackers(token: str, bot_repo: str, ledger_token: str, now: datetime | None = None,
                           upstream: bool = False) -> dict[str, int | None]:
    """Each tracked workflow's tracker rendered from the CI ledger. With *upstream*
    (``FAILURE_TRACKER_SOURCE=ledger``) into its issue on sgl-project/sglang, written with *token*,
    as the trackers from the analyses are; else into a shadow issue of *bot_repo* (``SHADOW_TITLE``)
    written with *ledger_token*, the bot repo's own (never upstream), to compare with the upstream
    one. *token* reads sglang, *ledger_token* the ledger.

    A tracker's first run from the ledger (a new shadow, or the upstream one the analyses kept until
    then, ``"source"`` in its state) merges every day of jobs the ledger keeps, within
    ``RUN_WINDOW_DAYS``, into what it holds; later ticks the days since the day before the last one
    (the newest run its state counted, or the issue's last update if earlier): a gap of ticks loses
    nothing. Day by day, as ticks would have merged them: a failure quiet for ``RETENTION_DAYS`` is
    archived before it fails again. With no daily issue yet, nothing is done, as upstream. Today's
    rows link the job's block in today's daily issue once the issue holds it (``_job_anchors()``):
    its per-job analysis, or with ``JOB_ANALYSES=off`` the one rendered from the ledger
    (``ledger_reports.py``), which the monitor writes in its next run; until then a failure keeps
    the link it had."""
    import ledger
    from itertools import groupby
    from ledger_render import JOBS_DAYS
    if not ledger_token or (not upstream and bot_repo.casefold() == REPO.casefold()):  # repo names ignore case
        raise ValueError(f"the shadow tracker is written with the bot repo's own token, never to {REPO}")
    now = now or datetime.now(timezone.utc)
    snapshot_utc = f"{now:%Y-%m-%d %H:%M} UTC"
    today = snapshot_utc.split(" ")[0]
    store = ledger.GitHubStore(ledger_token, bot_repo)
    daily = find_daily_issue(ledger_token, bot_repo, today)
    if not daily:
        log.info("No daily issue for %s; nothing to track", today)
        return {}
    bot_daily_url = f"https://github.com/{bot_repo}/issues/{daily}"
    # With the analyses off the monitor renders a job's block in its next run, after the ledger read
    # the job: a row links only a block the day's issue holds already (_job_anchors()).
    anchored = _job_anchors(ledger_token, bot_repo, daily)
    results: dict[str, int | None] = {}
    for wf, cfg in TRACKED_WORKFLOWS.items():
        if upstream:
            target, repo, label, issue_token = cfg, REPO, TRACKER_LABEL, token
        else:
            target = {"title": SHADOW_TITLE.format(title=cfg["title"]), "display": f"{cfg['display']} (shadow, from the CI ledger)"}
            repo, label, issue_token = bot_repo, SHADOW_LABEL, ledger_token
        try:
            num = find_or_create_tracker_issue(issue_token, target, repo=repo, label=label)
            issue = get_issue(issue_token, repo, num)
            state = load_state(issue.get("body", ""))
            last = min(d for d in (max((r[0] for r in state["runs"].values()), default="")[:10],
                                   (issue.get("updated_at") or "")[:10], today) if d)
            days = min(RUN_WINDOW_DAYS, _days_between(last, today) + 2) if state.get("source") == "ledger" else RUN_WINDOW_DAYS
            # Read once: the days to merge, and the summary's for the fixes.
            recs = ledger.load_jobs(store, now, days=max(days, JOBS_DAYS))
            since = f"{now - timedelta(days=days - 1):%Y-%m-%d}"
            mine = [r for r in recs if (r.get("completed_at") or "")[:10] >= since]
            fixes = ledger_fixes(token, store, now, {key for _, key, _ in _tracked_failures(mine, wf)}, recs)
            rows = ledger_rows(mine, wf, fixes, now)
            first, before = state.get("source") != "ledger", set(state["active"])
            for day, group in groupby(rows, key=lambda r: r["day"]):
                archive_quiet(state, day)
                group = list(group)
                for r in group if day == today else ():
                    r["keep_detail"] = anchored is None or r.get("job_id") not in anchored
                # Today's rows link the job's block in today's daily issue; an older day's has none there.
                state = merge_state(state, group, day, f"{bot_daily_url}#job-" if day == today else "",
                                    exact=True)
            if first and (adopted := adopt_history(state, before, {f"{r['test_file']}::{r['test_function']}" for r in rows})):
                log.info("[%s] %d failures the analyses named otherwise gave their history to the ledger's names", wf, adopted)
            state.update(source="ledger", exact=True)
            results[wf] = _publish(token, repo, num, issue, wf, target, state, snapshot_utc, bot_daily_url,
                                   sum(1 for r in rows if r["day"] == today), issue_token)
        except Exception as exc:
            log.error("[%s] tracker update from the ledger failed (%s)", wf, exc)
            results[wf] = None
    return results


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Update upstream per-workflow persistent Failure Trackers",
    )
    parser.add_argument("--bot-repo", required=True, help="e.g. bingxche/sglang-ci-bot")
    parser.add_argument("--date", help="Daily issue date YYYY-MM-DD (UTC). Default: today.")
    parser.add_argument(
        "--use-agent", action=argparse.BooleanOptionalAction,
        default=os.environ.get("USE_AGENT", "").lower() not in ("false", "0", "no"),
    )
    parser.add_argument(
        "--from-ledger", action="store_true",
        help="render each tracker from the CI ledger instead: into a shadow issue of --bot-repo "
             "(FAILURE_TRACKER_SOURCE=shadow; the upstream trackers are not touched), or with --upstream into them",
    )
    parser.add_argument(
        "--upstream", action="store_true",
        help="with --from-ledger: into the upstream trackers themselves (FAILURE_TRACKER_SOURCE=ledger)",
    )
    parser.add_argument(
        "--github-token",
        default=os.environ.get(
            "BOT_PAT", os.environ.get("GH_PAT", os.environ.get("GITHUB_TOKEN", "")),
        ),
    )
    args = parser.parse_args()

    logging.basicConfig(
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        level=logging.INFO, stream=sys.stdout,
    )
    if not args.github_token:
        log.error("GitHub token required (BOT_PAT / GH_PAT / GITHUB_TOKEN).")
        return 1

    if args.from_ledger and args.date:
        parser.error("--from-ledger renders today's trackers from the ledger; --date is the daily issue's")
    if args.upstream and not args.from_ledger:
        parser.error("--upstream is for --from-ledger; the analyses' trackers are upstream already")
    if args.from_ledger and not os.environ.get("LEDGER_TOKEN"):
        log.error("--from-ledger reads the ledger (and writes a shadow) with LEDGER_TOKEN, the bot repo's own token (github.token).")
        return 1
    results = update_ledger_trackers(args.github_token, args.bot_repo, os.environ["LEDGER_TOKEN"], upstream=args.upstream) \
        if args.from_ledger else update_trackers(
        args.github_token, args.bot_repo,
        date_str=args.date, use_agent=args.use_agent,
    )
    for wf, num in results.items():
        log.info("%s → issue %s", wf, f"#{num}" if num else "(failed)")
    # Fail the step so a tracker that stops updating shows up as a red run.
    return 1 if any(num is None for num in results.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
