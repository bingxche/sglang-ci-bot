#!/usr/bin/env python3
"""InferenceX Daily Report: how SemiAnalysis's published curves for MI355X and for B200 and
B300, with SGLang and with vLLM, changed since the last report, for InferenceX's current models of
the families the AMD team tracks, why, and with InferenceX's own comparison chart of each.

InferenceX (https://inferencex.semianalysis.com) publishes, per model, the latest curve of every
GPU x framework x precision x speculative-decoding method it runs, through the public API behind
its pages. A curve is a set of points (one per concurrency and parallelism), each with its
throughput per GPU and interactivity. This script, run once a day by ``perf-report.yml``:

1. reads InferenceX's model list and, of the models whose name starts with one of
   ``TRACKED_FAMILIES``, those InferenceX calls current (category ``default``) (``tracked_models()``);
2. reads each one's curves and keeps those of ``TRACKED_GPUS`` and ``TRACKED_FRAMEWORKS`` in
   aggregated serving (``build_curves()``): a disaggregated curve's per-GPU numbers are not
   comparable with a single node's;
3. compares them with the snapshot the last report before today saved (``changes()``), so a run
   InferenceX publishes late is still reported once; the first report compares with InferenceX
   as of yesterday;
4. compares MI355X with B200 and B300 on the same framework, precision, method and workload
   (``versus()``): the geometric mean of the throughput-per-GPU ratio at equal interactivity, over
   the interactivity range both curves cover, on each side's Pareto frontier (``ratio()``);
5. takes a screenshot of InferenceX's chart for each model x workload x precision x framework
   that has an MI355X curve (``plan_charts()``, ``take_screenshots()``): InferenceX shows SGLang
   and vLLM curves on separate charts only. An image is stored under a hash of its URL and what
   it draws, so a chart whose curves did not change is not taken again;
6. sorts the changes into high, medium and low priority by fixed rules on those numbers
   (``events()``, ``event_priority()``);
7. compares MI355X, each chip with its fastest engine, with every other chip on the agentic
   workload, draws every engine on AMD chips on a page of its own and takes a screenshot of it per
   model (``compare_lines()``, ``compare_part()``; the computing and drawing are in
   ``perf_compare.py``), and lists InferenceX's news of AMD and SGLang (``pick_news()``);
8. writes the images, the page and ``state.json`` to this repo's ``perf-report`` branch, and the
   report to the day's ``[InferenceX Daily Report]`` issue (``publish_issue()``).

Why each curve changed, which PRs did it and what to do is the analysis agent's
(``Task: InferenceX Daily Analysis``), run before the report by ``--analyze`` on a self-hosted
runner with a read-only token (``analyze()``). Code checks its notes (``validate_analysis()``)
and hands them to the report as a file (``--analysis``), which checks them again, reads every PR
they name or link (``analysis_notes()``, ``check_prs()``) and shows each note under the change it
was written on (``render_impact()``). The agent never sets a priority.
"""

import argparse
import base64
import hashlib
import io
import json
import logging
import math
import os
import re
import sys
import time
import traceback
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

import requests

import perf_compare
from ledger import GitHubStore, LocalStore
from ledger_render import CONFIDENCE_ORDER, _pr_ref, _text
from utils import (
    GH_RETRY_DELAYS,
    GH_RETRY_ERRORS,
    GH_RETRY_STATUSES,
    GH_TIMEOUT,
    GITHUB_ISSUE_BODY_MAX_BYTES,
    agent_failure_notice,
    create_github_issue,
    gh_get,
    gh_headers,
    redact_secrets,
    update_issue_body,
)

log = logging.getLogger("perf_report")

INFERENCEX = "https://inferencex.semianalysis.com"
INFERENCEX_API = f"{INFERENCEX}/api/v1"
INFERENCEX_PAGES = f"{INFERENCEX}/infx/inference/"
# InferenceX model names starting with these (any case) are tracked, in this order, while
# InferenceX lists them as current (category "default"): a new release is picked up when
# InferenceX makes it current, and a superseded one dropped when it is deprecated.
TRACKED_FAMILIES = ("Muse", "Ergo", "DeepSeek", "Kimi", "GLM", "Qwen", "MiniMax")
AMD_GPU = "mi355x"
NVIDIA_GPUS = ("b200", "b300")
TRACKED_GPUS = (AMD_GPU, *NVIDIA_GPUS)
TRACKED_FRAMEWORKS = ("sglang", "vllm")
SPEC_LABELS = {"mtp": "MTP", "draft_model": "draft model", "none": "no spec decoding"}
# How InferenceX names its precisions (its page code; /views/options lists the keys only).
PRECISION_LABELS = {"fp4": "FP4", "fp4fp8": "FP4+FP8", "fp8": "FP8", "bf16": "BF16", "int4": "INT4"}

BRANCH = "perf-report"
STATE_FILE = "state.json"
STATE_SCHEMA = 1
BRANCH_README = "State and chart images of `scripts/perf_report.py`. Written by code only.\n"
KEEP_SNAPSHOTS = 3
LABEL = "perf-report"
TITLE = "[InferenceX Daily Report] MI355X vs B200/B300 - {day}"
# The report's title before its rename (2026-12-22): a re-run of an earlier day edits its issue.
OLD_TITLES = ("[Perf Report] InferenceX MI355X vs B200/B300 - {day}",)
# InferenceX's news the report lists: of the last NEWS_DAYS days (the report's day included),
# those of AMD or with an SGLang engine, at most NEWS_MAX.
NEWS_DAYS = 7
NEWS_MAX = 10

# A curve change of at least this much (throughput at equal interactivity) is marked.
SIGNIFICANT_PCT = 3.0
# A change of at least this much ranks higher (event_priority()).
HIGH_PCT = 10.0
PRIORITIES = ("high", "medium", "low")
# The analysis agent: the changes it is asked about (highest priority first; the rest are shown
# as facts only), its time, the PRs code reads of its notes (named or linked), the size of the
# record it hands over, and the PRs a change may name.
ANALYSIS_EVENTS_MAX = 20
ANALYSIS_TIMEOUT_SECS = 2400
ANALYSIS_PRS_MAX = 60
ANALYSIS_RECORD_MAX_BYTES = 5_000_000
# How far back code deepens the agent's sglang clone at most (history_since()).
HISTORY_DAYS_MAX = 120
DEEPEN_TIMEOUT_SECS = 600
PRS_PER_EVENT = 5
PR_ROLES = ("cause", "recipe", "fix", "related")
# Interactivity values a ratio is taken at, evenly over the range both curves cover.
SAMPLES = 25
API_TIMEOUT = (10, 90)
API_RETRY_DELAYS = (5, 15, 45)
# The chart InferenceX draws: throughput per GPU against interactivity.
CHART_METRIC = "y_tpPerGpu"
CHART_XMODE = "interactivity"
VIEWPORT = {"width": 1400, "height": 1000}
SHOT_TIMEOUT_MS = 90_000
# What a screenshot leaves out: the overlays (the news dialog, the filter hint, the
# reproducibility nudge) and what InferenceX's own chart download leaves out (its `no-export`
# parts: the legend's curves that are off, the chart's controls and hints). The legend then
# shows the compared curves only; InferenceX marks the one its latest run updated in bold red.
HIDE_CSS = (
    '[data-testid="launch-modal"], [data-testid="filter-hint-nudge"], '
    '[data-testid="reproducibility-nudge"], [data-chart-floating-notice], '
    '[data-testid="chart-figure"] .no-export { display: none !important; }'
)
_CJK_RE = re.compile(r"[\u3000-\u9fff\uff00-\uffef]")


class InferenceXError(RuntimeError):
    """InferenceX did not answer, after the retries."""


# ---------------------------------------------------------------------------
# Reading InferenceX
# ---------------------------------------------------------------------------

def infx_get(path: str, params: dict | None = None):
    """GET one InferenceX API resource as JSON, retried after ``API_RETRY_DELAYS`` on a
    connection error, a server error or 429; raises ``InferenceXError`` when it does not answer."""
    url = f"{INFERENCEX_API}/{path}"
    error = ""
    for delay in (*API_RETRY_DELAYS, None):
        try:
            resp = requests.get(url, params=params, timeout=API_TIMEOUT)
            if resp.status_code == 200:
                return resp.json()
            error = f"HTTP {resp.status_code}"
            if resp.status_code < 500 and resp.status_code != 429:
                break
        except (requests.RequestException, ValueError) as e:
            error = f"{type(e).__name__}: {e}"
        if delay is None:
            break
        log.warning("InferenceX %s: %s; again in %d s", path, error, delay)
        time.sleep(delay)
    raise InferenceXError(f"{path} {params or ''}: {error}")


def tracked_models(options: dict) -> list[dict]:
    """InferenceX's current models whose name starts with one of ``TRACKED_FAMILIES``, in that
    order, each with its ``family``."""
    out, seen = [], set()
    for family in TRACKED_FAMILIES:
        for m in options.get("models") or []:
            name = m.get("name") or ""
            if m.get("category") == "default" and name.lower().startswith(family.lower()) and name not in seen:
                seen.add(name)
                out.append({**m, "family": family})
    return out


def labels_of(options: dict) -> dict:
    """Display names: GPUs, frameworks, workloads and precisions by InferenceX key, and each
    GPU's vendor."""
    precisions = {*PRECISION_LABELS, *(p for p in options.get("precisions") or [] if isinstance(p, str))}
    return {
        "gpu": {h["key"]: h.get("label") or h["key"] for h in options.get("hardware") or []},
        "framework": {f["key"]: f.get("label") or f["key"] for f in options.get("frameworks") or []},
        "scenario": {s["key"]: s.get("label") or s["key"] for s in options.get("scenarios") or []},
        "precision": {p: PRECISION_LABELS.get(p, p.upper()) for p in precisions},
        "vendor": {h["key"]: h.get("vendor") or "" for h in options.get("hardware") or []},
    }


def _point(row: dict) -> tuple[float, float] | None:
    """(interactivity, throughput per GPU) of one InferenceX row: the interactivity its chart
    shows (the headline P90 for agentic workloads, the median for fixed sequence lengths)."""
    metrics = row.get("metrics") or {}
    x = (row.get("headline") or {}).get("intvty")
    if x is None:
        x = metrics.get("median_intvty")
    y = metrics.get("tput_per_gpu")
    try:
        x, y = float(x), float(y)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(x) and math.isfinite(y)) or x <= 0 or y <= 0:
        return None
    return x, y


def _image(image: str | None) -> str:
    """``lmsysorg/sglang:tag@sha256:…`` -> ``sglang:tag``."""
    return (image or "").split("@", 1)[0].rsplit("/", 1)[-1]


def curve_key(model: str, row: dict) -> str:
    return "|".join((model, row.get("scenario") or "", row.get("precision") or "", row.get("framework") or "",
                     row.get("spec_method") or "none", row.get("hardware") or ""))


def _newest_release(rows: list[dict], db_keys: list[str]) -> list[dict]:
    """The rows of one curve's newest release. A model page can hold several releases (GLM-5.2
    and GLM-5.3); InferenceX's chart shows, per curve, only the release with the newest curve,
    the later one of the model's releases on a tie."""
    order = {k: i for i, k in enumerate(db_keys)}
    newest: dict[str, str] = {}
    for r in rows:
        rel = r.get("model") or ""
        newest[rel] = max(newest.get(rel, ""), r.get("curve_date") or r.get("date") or "")
    keep = max(newest, key=lambda rel: (newest[rel], order.get(rel, -1), rel))
    return [r for r in rows if (r.get("model") or "") == keep]


def build_curves(model: dict, rows: list[dict]) -> dict[str, dict]:
    """The tracked curves of one model, keyed by ``curve_key()``, each of its newest release only
    (``_newest_release()``). Each point is ``[interactivity, throughput per GPU, concurrency,
    row id, InferenceX run id]``."""
    deprecated = set(model.get("deprecatedScenarios") or [])
    grouped: dict[str, list] = {}
    for row in rows:
        if row.get("hardware") not in TRACKED_GPUS or row.get("framework") not in TRACKED_FRAMEWORKS:
            continue
        if row.get("disagg") or not row.get("scenario") or row["scenario"] in deprecated:
            continue
        if row.get("id") is None or _point(row) is None:
            continue
        grouped.setdefault(curve_key(model["name"], row), []).append(row)
    curves: dict[str, dict] = {}
    for key, group in grouped.items():
        group = _newest_release(group, model.get("dbKeys") or [])
        first = group[0]
        c = curves[key] = {
            "model": model["name"], "scenario": first["scenario"], "precision": first.get("precision") or "",
            "framework": first["framework"], "spec": first.get("spec_method") or "none", "gpu": first["hardware"],
            "points": [], "releases": sorted({r.get("model") or "" for r in group} - {""}),
            "images": sorted({_image(r["image"]) for r in group if r.get("image")}), "runs": {},
            "date": max(r.get("curve_date") or r.get("date") or "" for r in group),
        }
        for row in group:
            x, y = _point(row)
            run = str(row.get("github_run_id") or row.get("curve_workflow_run_id") or "")
            c["points"].append([round(x, 3), round(y, 2), row.get("conc"), str(row["id"]), run])
            if run and row.get("run_url"):
                c["runs"][run] = row["run_url"]
        c["points"].sort(key=lambda p: (p[0], p[3]))
    return curves


def compare_point(row: dict) -> tuple[float, float] | None:
    """(P90 interactivity, throughput per chip) of an agentic row for the every-engine
    comparison: the headline interactivity, else the P90 one. InferenceX's throughput per GPU is
    already per physical chip for disaggregated and multi-node rows."""
    metrics = row.get("metrics") or {}
    x = (row.get("headline") or {}).get("intvty")
    if x is None:
        x = metrics.get("p90_intvty")
    try:
        x, y = float(x), float(metrics.get("tput_per_gpu"))
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(x) and math.isfinite(y)) or x <= 0 or y <= 0:
        return None
    return x, y


def _deploy(row: dict) -> list[str]:
    kind = "disagg" if row.get("disagg") else "multi-node" if row.get("is_multinode") else "single-node"
    return [kind] + (["offload"] if row.get("offload_mode") == "on" else [])


def compare_lines(model: dict, rows: list[dict]) -> dict[str, dict]:
    """Every line of *model* on the agentic workload, for the every-engine comparison
    (``perf_compare``): every chip, framework, speculative-decoding method and precision, with
    their single-node, multi-node, disaggregated and offloaded rows together, previews too; each
    of its newest release (``_newest_release()``) and reduced to its Pareto front
    (``frontier()``), keyed by ``perf_compare.line_key()``."""
    if perf_compare.COMPARE_SCENARIO in (model.get("deprecatedScenarios") or []):
        return {}
    grouped: dict[str, list] = {}
    for row in rows:
        if row.get("scenario") != perf_compare.COMPARE_SCENARIO or row.get("id") is None:
            continue
        if not row.get("hardware") or not row.get("framework") or compare_point(row) is None:
            continue
        key = perf_compare.line_key(row["hardware"], row["framework"], row.get("spec_method") or "none",
                                    row.get("precision") or "")
        grouped.setdefault(key, []).append(row)
    lines = {}
    for key, group in sorted(grouped.items()):
        group = _newest_release(group, model.get("dbKeys") or [])
        chip, engine, spec, precision = key.split("|")
        lines[key] = {
            "chip": chip, "engine": engine, "spec": spec, "precision": precision,
            "date": max(r.get("curve_date") or r.get("date") or "" for r in group),
            "ids": sorted({str(r["id"]) for r in group}),
            "deploy": sorted({k for r in group for k in _deploy(r)}),
            "front": [[round(x, 3), round(y, 2)] for x, y in frontier([compare_point(r) for r in group])],
        }
    return lines


def benchmark_rows(model: dict, day: date | None = None) -> list[dict]:
    """InferenceX's rows of *model*: its latest curves, or as it had them at the end of *day*.
    An answer that is not a list of rows is no answer."""
    params = {"model": model["name"], **({"date": day.isoformat()} if day else {})}
    rows = infx_get("benchmarks", params)
    if not isinstance(rows, list):
        raise InferenceXError(f"benchmarks {params}: not a list of rows ({type(rows).__name__})")
    return rows


def read_inferencex(day: date, as_of: bool = False) -> dict:
    """Everything the report needs from InferenceX: the tracked models, their curves (now, or as
    of the end of *day* with *as_of*), every agentic line of each for the every-engine comparison
    (``lines``, by model: ``compare_lines()``), the models it did not answer for, the display
    names, and every model's name in InferenceX's own order (``listed``)."""
    options = infx_get("views/options")
    models = tracked_models(options)
    if not models:
        raise InferenceXError("no current model of the tracked families in /views/options")
    curves, lines, unread = {}, {}, []
    for m in models:
        try:
            rows = benchmark_rows(m, day if as_of else None)
        except InferenceXError as e:
            log.warning("skipping %s: %s", m["name"], e)
            unread.append(m["name"])
            continue
        curves.update(build_curves(m, rows))
        lines[m["name"]] = compare_lines(m, rows)
    if len(unread) == len(models):
        raise InferenceXError("InferenceX answered for none of the tracked models")
    return {"models": models, "curves": curves, "lines": lines, "unread": unread, "labels": labels_of(options),
            "listed": [m.get("name") for m in options.get("models") or []]}


def inferencex_as_of(models: list[dict], day: date, vendors: dict) -> dict:
    """The tracked curves as InferenceX had them at the end of *day*: the first report's baseline,
    with what a snapshot keeps of each model for the every-engine comparison (``compare``:
    ``perf_compare.compare_record()``, by model, *vendors* naming each chip's), and the models
    InferenceX did not answer for (``unread``), left out of both."""
    curves, compare, unread = {}, {}, []
    for m in models:
        try:
            rows = benchmark_rows(m, day)
        except InferenceXError as e:
            log.warning("no baseline for %s: %s", m["name"], e)
            unread.append(m["name"])
            continue
        curves.update(build_curves(m, rows))
        compare[m["name"]] = perf_compare.compare_record(m["name"], compare_lines(m, rows), vendors)
    return {"date": day.isoformat(), "curves": curves, "compare": compare, "unread": unread, "source": "inferencex"}


def compare_baseline(models: list[dict], baseline: dict, vendors: dict) -> dict[str, dict]:
    """The baseline's every-engine records, by model (``perf_compare.compare_record()``): its
    snapshot's ``compare``; for a snapshot from before the every-engine comparison, which has
    none, InferenceX as of the baseline's day. A model the baseline does not have is one
    InferenceX has listed since: its record is empty, so its results are new. One InferenceX did
    not answer for then (``unread``) is left out: its changes are unknown."""
    if not isinstance(baseline.get("compare"), dict):
        log.info("the baseline of %s has no every-engine record: InferenceX is read as of that day", baseline["date"])
        baseline = inferencex_as_of(models, date.fromisoformat(baseline["date"]), vendors)
    records, unread = baseline["compare"], baseline.get("unread") or []
    return {**{m["name"]: perf_compare.empty_record() for m in models if m["name"] not in unread}, **records}


def english(name: str) -> str:
    """The English part of an InferenceX run name (``English / 中文``), without ``Run Sweep - ``."""
    parts = []
    for part in (name or "").split(" / "):
        if _CJK_RE.search(part):
            break
        parts.append(part)
    text = " / ".join(parts).strip() or (name or "").strip()
    text = re.sub(r"^Run Sweep\s*-\s*", "", text).strip()
    return text if len(text) <= 140 else text[:137].rstrip() + "…"


def read_changelog(since: str, until: str) -> dict[str, dict]:
    """InferenceX's runs from *since* to *until* (dates), by GitHub run id: name, link and the
    changelog entries of the InferenceX PR behind it (``changes``: its link, description, config
    keys and the base and head commits on InferenceX's main; a run can have entries on two days).
    Empty when InferenceX does not answer: the report then links the runs without their names."""
    try:
        data = infx_get("workflow-changelogs", {"from": since, "to": until})
    except InferenceXError as e:
        log.warning("no changelog: %s", e)
        return {}
    runs: dict[str, dict] = {}
    entries: dict[str, list] = {}
    for d in (data or {}).get("dates") or []:
        for r in d.get("runs") or []:
            if r.get("github_run_id"):
                runs[str(r["github_run_id"])] = {"name": english(r.get("name") or ""), "url": r.get("html_url")}
        for e in d.get("changelogs") or []:
            if not e.get("workflow_run_id"):
                continue
            entry = {"pr": e.get("pr_link") or "", "description": " ".join(str(e.get("description") or "").split())[:1500],
                     "keys": [k for k in e.get("config_keys") or [] if isinstance(k, str)][:12],
                     "base": e.get("base_ref") or "", "head": e.get("head_ref") or ""}
            have = entries.setdefault(str(e["workflow_run_id"]), [])
            if entry not in have:
                have.append(entry)
    for run, es in entries.items():
        runs.setdefault(run, {"name": "", "url": None})["changes"] = es
    return runs


def read_news() -> list[dict] | None:
    """InferenceX's news entries (``/api/v1/news``), None when it does not answer (the report then
    says so and goes out)."""
    try:
        data = infx_get("news")
    except InferenceXError as e:
        log.warning("no news: %s", e)
        return None
    entries = data.get("entries") if isinstance(data, dict) else None
    return [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else None


def pick_news(entries: list[dict], day: date) -> list[dict]:
    """The news the report lists: entries of AMD (``vendors``), then entries with an SGLang
    engine, each once (by id), dated within the ``NEWS_DAYS`` days ending on *day*, newest day
    first (AMD's first within a day), at most ``NEWS_MAX``."""
    def names(e: dict, field: str) -> list:  # a field of another shape names nothing
        return e[field] if isinstance(e.get(field), list) else []

    lo, hi = (day - timedelta(days=NEWS_DAYS - 1)).isoformat(), day.isoformat()
    amd = [e for e in entries if "amd" in names(e, "vendors")]
    sglang = [e for e in entries if any("sglang" in str(x) for x in names(e, "engines"))]
    seen, out = set(), []
    for e in amd + sglang:
        d = str(e.get("date") or "")[:10]
        # An entry without an id is known by its day and title.
        key = str(e["id"]) if e.get("id") is not None else (d, str(e.get("title")))
        if key in seen or not lo <= d <= hi:
            continue
        seen.add(key)
        out.append(e)
    out.sort(key=lambda e: str(e.get("date") or "")[:10], reverse=True)  # stable: AMD's first within a day
    return out[:NEWS_MAX]


_SGLANG = "sgl-project/sglang"
_VLLM = "vllm-project/vllm"
# What an image tag (as ``_image()`` keeps it) says about the code it ran. The dated ROCm nightly
# goes first: its tag starts with the release it builds on.
_IMAGE_SOURCES = (
    (re.compile(r"^(?:sglang-rocm(?:-nightly)?|sgl-dev):v[\w.]+-(rocm\w*)-mi3\d+x-(\d{8})$"), _SGLANG, "rocm-nightly"),
    (re.compile(r"^sglang(?:-nightly)?:nightly-dev(?:-cu\d+)?-\d{8}-([0-9a-f]{7,40})$"), _SGLANG, "commit"),
    (re.compile(r"^sglang(?:-rocm)?:(v\d+\.\d+\.\d+(?:\.post\d+|rc\d+)?)(?:-[\w.-]+)?$"), _SGLANG, "tag"),
    (re.compile(r"^vllm-openai(?:-rocm)?:(?:cu\d+-)?nightly-(?:rocm\d+-)?([0-9a-f]{40})$"), _VLLM, "commit"),
    (re.compile(r"^vllm-openai(?:-rocm)?:(v\d+\.\d+\.\d+(?:\.post\d+|rc\d+)?)$"), _VLLM, "tag"),
)
# sglang's scheduled workflow that builds each ROCm's dated nightly, and whether it builds the
# run's own commit (rocm10: SGL_BRANCH=$GITHUB_SHA) or clones main when its build gets there
# (rocm720 and rocm724: SGL_BRANCH=main, a --no-cache build of an hour or more).
_NIGHTLY_WORKFLOWS = {"rocm10": ("release-docker-amd-rocm10.yml", True),
                      "rocm720": ("release-docker-amd-rocm720-nightly.yml", False),
                      "rocm724": ("release-docker-amd-rocm720-nightly.yml", False)}


def image_source(image: str) -> dict | None:
    """The code an image ran, from its tag: a ``commit`` or a release ``tag`` of SGLang or vLLM,
    or SGLang's dated ROCm nightly (``rocm-nightly``: main as built by sglang's scheduled image
    build of that day, with its ``workflow`` when known and whether that builds the run's own
    commit, ``exact``). None for a custom tag, whose only identity is its digest."""
    for pattern, repo, kind in _IMAGE_SOURCES:
        m = pattern.match(image or "")
        if m:
            if kind == "rocm-nightly":
                workflow, exact = _NIGHTLY_WORKFLOWS.get(m.group(1), (None, False))
                return {"repo": repo, "kind": kind, "rocm": m.group(1), "ref": m.group(2),
                        "workflow": workflow, "exact": exact}
            return {"repo": repo, "kind": kind, "ref": m.group(1)}
    return None


def compare_url(old: str, new: str) -> str | None:
    """GitHub's comparison of the code of two images, when both name a commit or tag of one repo."""
    a, b = image_source(old), image_source(new)
    if a and b and a["repo"] == b["repo"] and a["kind"] in ("commit", "tag") and b["kind"] in ("commit", "tag") \
            and a["ref"] != b["ref"]:
        return f"https://github.com/{a['repo']}/compare/{a['ref']}...{b['ref']}"
    return None


# ---------------------------------------------------------------------------
# Comparing curves
# ---------------------------------------------------------------------------

def frontier(points: list) -> list[tuple[float, float]]:
    """The Pareto frontier of *points* (``[x, y, …]``, higher is better on both), by increasing x:
    the curve InferenceX draws with "Optimal Only"."""
    best, out = -math.inf, []
    for p in sorted(points, key=lambda p: (-p[0], -p[1])):
        if p[1] > best:
            out.append((p[0], p[1]))
            best = p[1]
    return out[::-1]


def interp(front: list[tuple[float, float]], x: float) -> float:
    """y of *front* at *x*, linear between its points (the end value outside them)."""
    if x <= front[0][0]:
        return front[0][1]
    for (x0, y0), (x1, y1) in zip(front, front[1:]):
        if x <= x1:
            return y0 if x1 == x0 else y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return front[-1][1]


def ratio(num: list, den: list) -> dict | None:
    """How *num*'s throughput compares with *den*'s at equal interactivity: the geometric mean of
    the ratio of their frontiers at ``SAMPLES`` interactivity values over the range both cover,
    with that range (``lo``, ``hi``). None when the ranges do not meet."""
    fn, fd = frontier(num), frontier(den)
    if not fn or not fd:
        return None
    lo, hi = max(fn[0][0], fd[0][0]), min(fn[-1][0], fd[-1][0])
    if hi < lo:
        return None
    xs = [lo] if hi == lo else [lo + (hi - lo) * i / (SAMPLES - 1) for i in range(SAMPLES)]
    logs = [math.log(interp(fn, x) / interp(fd, x)) for x in xs]
    return {"ratio": math.exp(sum(logs) / len(logs)), "lo": lo, "hi": hi}


def _ids(curve: dict) -> list[str]:
    return sorted(p[3] for p in curve["points"])


def _drawn(curve: dict) -> list[tuple]:
    """Each point's row and numbers: a row InferenceX revises in place changes the curve too."""
    return sorted((p[3], p[0], p[1]) for p in curve["points"])


def _peak(curve: dict) -> float:
    return max(p[1] for p in curve["points"])


def changes(old: dict[str, dict], new: dict[str, dict], tracked: set[str]) -> list[dict]:
    """What changed from the baseline's curves to today's: ``new`` (a curve the baseline did not
    have), ``gone`` (no longer published, or its model is no longer current: ``untracked``) and
    ``updated`` (a curve whose points changed, with ``delta``, its ``ratio()`` to the old one)."""
    out = []
    for key in sorted(set(old) | set(new)):
        o, n = old.get(key), new.get(key)
        if n is None:
            out.append({"kind": "gone", "key": key, "curve": o, "untracked": o["model"] not in tracked})
        elif o is None:
            out.append({"kind": "new", "key": key, "curve": n})
        elif _drawn(o) != _drawn(n):
            out.append({"kind": "updated", "key": key, "curve": n, "old": o, "delta": ratio(n["points"], o["points"])})
    return out


def group_key(c: dict) -> tuple:
    """Curves compared with each other: one model, workload, precision, framework and method."""
    return c["model"], c["scenario"], c["precision"], c["framework"], c["spec"]


def versus(curves: dict[str, dict]) -> dict[tuple, dict]:
    """MI355X against each of ``NVIDIA_GPUS``, per ``group_key()`` that has an MI355X curve:
    ``ratio()`` of MI355X's curve to the NVIDIA GPU's (None without one, or when they do not meet),
    with ``releases``: the releases of the model the two curves ran (MI355X's, the NVIDIA GPU's),
    which differ where InferenceX's chart mixes them (GLM-5.2's shows each curve's newest of
    GLM-5.2 and GLM-5.3)."""
    groups: dict[tuple, dict] = {}
    for c in curves.values():
        groups.setdefault(group_key(c), {})[c["gpu"]] = c
    out = {}
    for g, by_gpu in groups.items():
        amd = by_gpu.get(AMD_GPU)
        if not amd:
            continue
        out[g] = {}
        for gpu in NVIDIA_GPUS:
            nv = by_gpu.get(gpu)
            r = ratio(amd["points"], nv["points"]) if nv else None
            if r:
                r["releases"] = ("/".join(amd.get("releases") or ["?"]), "/".join(nv.get("releases") or ["?"]))
            out[g][gpu] = r
    return out


# ---------------------------------------------------------------------------
# Events and their priority
# ---------------------------------------------------------------------------

def _fingerprint(change: dict) -> str:
    """What a change is: the points before and after. A note written on it fits no other change."""
    old = change.get("old") if change["kind"] == "updated" else None
    drawn = [_drawn(old) if old else None, _drawn(change["curve"]), change["kind"]]
    return hashlib.sha256(json.dumps(drawn).encode()).hexdigest()[:16]


def _gaps(change: dict, vs: dict, vs_before: dict) -> list[dict]:
    """The MI355X-vs-NVIDIA comparisons a change moves, before (``was``) and after (``now``):
    for an MI355X curve every NVIDIA GPU's of its group, for an NVIDIA curve its own."""
    c = change["curve"]
    g = group_key(c)
    gpus = NVIDIA_GPUS if c["gpu"] == AMD_GPU else (c["gpu"],) if c["gpu"] in NVIDIA_GPUS else ()
    out = []
    for gpu in gpus:
        now, was = ((vs.get(g) or {}).get(gpu) or {}).get("ratio"), ((vs_before.get(g) or {}).get(gpu) or {}).get("ratio")
        if now is not None or was is not None:
            out.append({"gpu": gpu, "was": was, "now": now})
    return out


def event_priority(change: dict, gaps: list[dict]) -> tuple[str, list[str]]:
    """The change's priority by fixed rules on its numbers, and the rules it met. The agent never
    sets it. Numbers count as the report shows them: ratios to two decimals, percentages to one.

    - high: an MI355X curve down ``HIGH_PCT`` or more at equal interactivity; MI355X falling
      behind B200 or B300 (from 1.00x or more to under it); an MI355X curve InferenceX no longer
      publishes while the model is current and the workload not deprecated.
    - medium: an MI355X curve down ``SIGNIFICANT_PCT`` or more; MI355X behind on a comparison the
      last report did not have; MI355X's ratio to B200 or B300 down ``HIGH_PCT`` or more; a B200 or
      B300 curve MI355X is compared with up ``HIGH_PCT`` or more.
    - low: everything else (gains of MI355X, new curves, changes under ``SIGNIFICANT_PCT``, curves
      MI355X is not compared with, curves of a workload InferenceX deprecated)."""
    c = change["curve"]
    amd = c["gpu"] == AMD_GPU
    gpu = c["gpu"].upper()
    pct = round((change["delta"]["ratio"] - 1) * 100, 1) if change.get("delta") else None
    high, medium = [], []
    if amd and pct is not None and pct <= -HIGH_PCT:
        high.append(f"MI355X throughput {pct:+.1f}%")
    elif amd and pct is not None and pct <= -SIGNIFICANT_PCT:
        medium.append(f"MI355X throughput {pct:+.1f}%")
    if amd and change["kind"] == "gone" and not change.get("untracked") and not change.get("deprecated"):
        high.append("InferenceX no longer publishes this MI355X curve")
    if not amd and pct is not None and pct >= HIGH_PCT and any(g["now"] is not None for g in gaps):
        medium.append(f"{gpu} throughput {pct:+.1f}% on a curve MI355X is compared with")
    for g in gaps:
        was = round(g["was"], 2) if g["was"] is not None else None
        now = round(g["now"], 2) if g["now"] is not None else None
        name = g["gpu"].upper()
        if now is None:
            continue
        if was is not None and was >= 1 > now:
            high.append(f"MI355X fell behind {name}: {was:.2f}× → {now:.2f}×")
        elif was is None and now < 1:
            medium.append(f"MI355X behind {name} on a new comparison: {now:.2f}×")
        elif was and now / was <= 1 - HIGH_PCT / 100:
            medium.append(f"MI355X vs {name} {was:.2f}× → {now:.2f}×")
    level = "high" if high else "medium" if medium else "low"
    return level, high or medium


def events(found: list[dict], vs: dict, vs_before: dict, order) -> list[dict]:
    """Each change with its priority (``event_priority()``), the comparisons it moves, its key
    (kind and curve, the same in the analysis and the report step) and ``fp`` (``_fingerprint()``),
    highest priority first, then in report order (*order*: ``_order()``), numbered ``E1``…"""
    out = []
    for ch in found:
        gaps = _gaps(ch, vs, vs_before)
        level, reasons = event_priority(ch, gaps)
        out.append({**ch, "event": f"{ch['kind']}|{ch['key']}", "fp": _fingerprint(ch), "gaps": gaps,
                    "priority": level, "reasons": reasons})
    rank = {p: i for i, p in enumerate(PRIORITIES)}
    out.sort(key=lambda e: (rank[e["priority"]], order(e["curve"]), e["kind"]))
    for i, e in enumerate(out, 1):
        e["id"] = f"E{i}"
    return out


# ---------------------------------------------------------------------------
# Charts
# ---------------------------------------------------------------------------

def chart_url(model: dict, scenario: str, precision: str, framework: str, active: list[str]) -> str:
    """InferenceX's chart of *model* with only the *active* curves (``<gpu>_<framework>``) on:
    throughput per GPU against interactivity, Pareto frontiers, aggregated serving. A model whose
    speculative drafters InferenceX keeps apart (its ``engines``) gets the framework's engine."""
    params = {
        "i_seq": scenario, "i_prec": precision, "i_metric": CHART_METRIC, "i_xmode": CHART_XMODE,
        "i_disagg": "agg", "i_active": ",".join(active),
    }
    if framework in {e.get("id") for e in model.get("engines") or []}:
        params["g_engine"] = framework
    return f"{INFERENCEX_PAGES}{model['compareSlug']}?{urlencode(params, safe=',/')}"


def plan_charts(models: list[dict], curves: dict[str, dict]) -> list[dict]:
    """One chart per model x workload x precision x framework with an MI355X curve, in model
    order, with the image path its URL and the points it shows hash to."""
    charts = []
    for m in models:
        if not m.get("compareSlug"):
            log.warning("no chart of %s: InferenceX gives it no page", m["name"])
            continue
        groups: dict[tuple, list] = {}
        for c in curves.values():
            if c["model"] == m["name"]:
                groups.setdefault((c["scenario"], c["precision"], c["framework"]), []).append(c)
        for (scenario, precision, framework), cs in sorted(groups.items()):
            if not any(c["gpu"] == AMD_GPU for c in cs):
                continue
            gpus = [g for g in TRACKED_GPUS if any(c["gpu"] == g for c in cs)]
            active = [f"{g}_{framework}" for g in gpus]
            url = chart_url(m, scenario, precision, framework, active)
            # What the chart draws: each point's row, place and curve, so a row InferenceX
            # revises in place gets a new image too; and how (HIDE_CSS), so a new look
            # takes every chart again once.
            shown = sorted([p[3], p[0], p[1], c["gpu"], c["spec"]] for c in cs for p in c["points"])
            fingerprint = hashlib.sha256("\n".join((url, HIDE_CSS, json.dumps(shown))).encode()).hexdigest()[:16]
            charts.append({
                "model": m["name"], "scenario": scenario, "precision": precision, "framework": framework,
                "active": active, "url": url, "path": f"images/{fingerprint}.png",
                "date": max(c["date"] for c in cs),
            })
    return charts


_PAGE_STATE_JS = """() => {
  const fig = document.querySelector('[data-testid="chart-figure"]');
  if (!fig) return null;
  const boxes = [...fig.querySelectorAll('[data-testid="chart-legend"] input[type=checkbox]')];
  return {
    checked: boxes.filter(b => b.checked).map(b => b.id.replace(/^checkbox-/, '')),
    title: (fig.querySelector('h2') || {}).textContent || '',
    text: fig.innerText || '',
    conflict: !!document.querySelector('[data-testid^="engine-comparison-conflict"]'),
  };
}"""


_METRIC_RE = re.compile(r"(?<!Input )(?<!Output )Token Throughput per Chip vs\.")


def check_page(state: dict | None, chart: dict, scenario_label: str, precision_labels: dict) -> str | None:
    """Why a loaded chart is not the one asked for (None when it is): it must show throughput
    per GPU ("Token Throughput per Chip", not input or output tokens only) against interactivity,
    for the workload asked, with exactly the curves asked for on, no other precision, and no
    engine conflict."""
    if not state:
        return "no chart on the page"
    if state.get("conflict"):
        return "InferenceX refused to show these engines together"
    checked = set(state.get("checked") or [])
    if checked - set(chart["active"]):
        return "curves not asked for are on: " + ", ".join(sorted(checked - set(chart["active"])))
    if set(chart["active"]) - checked:
        return "curves asked for are not on: " + ", ".join(sorted(set(chart["active"]) - checked))
    title = state.get("title") or ""
    if not _METRIC_RE.search(title):
        return f"unexpected metric: {title!r}"
    text = state.get("text") or ""
    if "Interactivity (tok/s/user)" not in text:
        return "the x axis is not interactivity"
    if scenario_label and scenario_label not in text:
        return f"workload {scenario_label!r} not shown"
    # A curve's label ends in "<precision> (<framework>)"; FP8 must not match "FP4+FP8 (".
    others = {v for k, v in precision_labels.items() if k != chart["precision"]}
    if any(re.search(rf"(?<![\w+]){re.escape(p)} \(", text) for p in others):
        return "another precision is on the chart"
    return None


def compress_png(data: bytes) -> bytes:
    """A chart screenshot as a 256-colour PNG (about a third of the size); as it is without Pillow."""
    try:
        from PIL import Image
    except ImportError:
        return data
    img = Image.open(io.BytesIO(data)).convert("RGB").quantize(colors=256, dither=Image.Dither.NONE)
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


def _why(e: BaseException) -> str:
    """An exception in one line."""
    first = (str(e).splitlines() or [""])[0][:200]
    return f"{type(e).__name__}: {first}" if first else type(e).__name__


def take_screenshots(charts: list[dict], labels: dict) -> dict[str, dict]:
    """Screenshot of each chart's figure on InferenceX, by image path: ``{"png": bytes}``, or
    ``{"error": why}`` when the page failed ``check_page()`` or did not load."""
    from playwright.sync_api import sync_playwright

    results = {}
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport=VIEWPORT, device_scale_factor=1, locale="en-US",
                                  color_scheme="light", timezone_id="UTC")
        for chart in charts:
            page = None
            try:
                page = ctx.new_page()
                page.goto(chart["url"], wait_until="networkidle", timeout=SHOT_TIMEOUT_MS)
                page.wait_for_selector('[data-testid="chart-figure"] [data-testid="chart-legend"] input[type=checkbox]',
                                       state="attached", timeout=SHOT_TIMEOUT_MS)
                page.keyboard.press("Escape")
                page.wait_for_timeout(2000)  # the curves' transitions
                state = page.evaluate(_PAGE_STATE_JS)
                why = check_page(state, chart, labels["scenario"].get(chart["scenario"], ""), labels["precision"])
                if why:
                    results[chart["path"]] = {"error": why}
                    continue
                page.add_style_tag(content=HIDE_CSS)
                page.wait_for_timeout(300)
                png = page.locator('[data-testid="chart-figure"]').first.screenshot(animations="disabled",
                                                                                   timeout=SHOT_TIMEOUT_MS)
                results[chart["path"]] = {"png": compress_png(png)}
            except Exception as e:  # a page that did not load is reported, not fatal
                results[chart["path"]] = {"error": _why(e)}
            finally:
                if page is not None:
                    page.close()
        browser.close()
    return results


COMPARE_SHOT_TIMEOUT_MS = 30_000


def _local_only(route) -> None:
    """The comparison page asks for nothing: any http(s) request it makes is refused."""
    if route.request.url.lower().startswith(("http:", "https:")):
        route.abort()
    else:
        route.continue_()


def take_compare_shots(page: Path, plans: list[dict]) -> dict[str, dict]:
    """Screenshot of each model's chart on the comparison page (``perf_compare.plan_shots()``),
    opened from the file *page* at the plan's state, by image path: ``{"png": bytes}``, or
    ``{"error": why}``: a page that did not draw, or whose script failed. No request leaves it."""
    from playwright.sync_api import sync_playwright

    results = {}
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport=perf_compare.SHOT_VIEWPORT, device_scale_factor=1, locale="en-US",
                                  color_scheme="light", timezone_id="UTC")
        ctx.route("**/*", _local_only)
        for plan in plans:
            tab, errors = None, []
            try:
                tab = ctx.new_page()
                tab.on("pageerror", lambda e, errors=errors: errors.append(str(e)))
                tab.goto(f"{page.resolve().as_uri()}#{plan['state']}", wait_until="load", timeout=COMPARE_SHOT_TIMEOUT_MS)
                tab.wait_for_selector("body[data-ready='1']", state="attached", timeout=COMPARE_SHOT_TIMEOUT_MS)
                if errors:
                    results[plan["path"]] = {"error": f"the page's script failed: {errors[0].splitlines()[0][:200]}"}
                    continue
                png = tab.locator("#figure").screenshot(animations="disabled", timeout=COMPARE_SHOT_TIMEOUT_MS)
                results[plan["path"]] = {"png": compress_png(png)}
            except Exception as e:  # one chart that did not draw is reported, not fatal
                why = f"the page's script failed: {errors[0].splitlines()[0][:200]}" if errors else _why(e)
                results[plan["path"]] = {"error": why}
            finally:
                if tab is not None:
                    tab.close()
        browser.close()
    return results


# ---------------------------------------------------------------------------
# State and images
# ---------------------------------------------------------------------------

class LocalReportStore(LocalStore):
    """``state.json`` and the images in a directory, for local runs and tests."""

    def has(self, path: str) -> bool:
        return (self.root / path).exists()

    def put_bytes(self, path: str, data: bytes, message: str) -> None:
        f = self.root / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)

    def url(self, path: str) -> str:
        return (self.root / path).resolve().as_uri()

    def blob_url(self, path: str) -> str:
        """Where a reader opens a file that is not an image: the file itself here."""
        return self.url(path)


class GitHubReportStore(GitHubStore):
    """``state.json`` and the images on this repo's ``perf-report`` branch. An image's path is a
    hash of what it shows, so a file once written never changes and its branch URL stays valid."""

    def __init__(self, token: str, repo: str):
        super().__init__(token, repo, BRANCH)

    def has(self, path: str) -> bool:
        """Whether the branch holds *path* (False with no branch yet); retried like every read."""
        resp = gh_get(f"{self.base}/contents/{path}", params={"ref": self.branch},
                      headers={**gh_headers(self.token), "Accept": "application/vnd.github.object+json"})
        if resp.status_code == 404:
            return False
        resp.raise_for_status()
        return True

    def put_bytes(self, path: str, data: bytes, message: str) -> None:
        """Write a new image. Its path is a hash of what it shows, so a file already at the path is
        this image: a write refused because the file exists (422), and a failed write that went
        through after all, are done. A conflict (409: the branch moved), a server error or no
        answer is sent again after ``GH_RETRY_DELAYS``."""
        body = {"message": message, "branch": self.branch, "content": base64.b64encode(data).decode()}
        resp, failed = None, None
        for delay in (*GH_RETRY_DELAYS, None):
            try:
                resp, failed = requests.put(f"{self.base}/contents/{path}", headers=gh_headers(self.token),
                                            json=body, timeout=GH_TIMEOUT), None
            except GH_RETRY_ERRORS as e:
                resp, failed = None, e
            if resp is not None and resp.ok:
                return
            if resp is not None and resp.status_code not in {409, 422, *GH_RETRY_STATUSES}:
                break
            if self.has(path):
                return
            if delay is None:
                break
            log.warning("writing %s: %s; again in %d s", path,
                        resp.status_code if resp is not None else type(failed).__name__, delay)
            time.sleep(delay)
        if resp is None:
            raise failed
        resp.raise_for_status()

    def url(self, path: str) -> str:
        return f"https://raw.githubusercontent.com/{self.repo}/{self.branch}/{path}"

    def blob_url(self, path: str) -> str:
        """GitHub's page of a file on the branch: raw.githubusercontent.com serves an ``.html``
        as text/plain, so the comparison page is linked here, with its *Download raw file*."""
        return f"https://github.com/{self.repo}/blob/{self.branch}/{path}"


def read_state(store) -> tuple[dict, str | None]:
    """``state.json`` and its version; an empty state when there is none (or no branch yet)."""
    try:
        data, version = store.get(STATE_FILE)
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            return {"schema": STATE_SCHEMA, "snapshots": []}, None
        raise
    if not data or data.get("schema") != STATE_SCHEMA:
        return {"schema": STATE_SCHEMA, "snapshots": []}, version
    return data, version


def baseline_of(state: dict, day: date) -> dict | None:
    """The newest saved snapshot from before *day*: what a re-run of the day compares with too."""
    before = [s for s in state.get("snapshots") or [] if s.get("date", "") < day.isoformat()]
    return max(before, key=lambda s: s["date"]) if before else None


def with_snapshot(state: dict, snapshot: dict) -> dict:
    """*state* with *snapshot* in place of any of its day, keeping the newest ``KEEP_SNAPSHOTS``."""
    snaps = [s for s in state.get("snapshots") or [] if s.get("date") != snapshot["date"]] + [snapshot]
    snaps.sort(key=lambda s: s["date"])
    return {"schema": STATE_SCHEMA, "snapshots": snaps[-KEEP_SNAPSHOTS:]}


# ---------------------------------------------------------------------------
# The report
# ---------------------------------------------------------------------------

def _num(v: float) -> str:
    return f"{v / 1000:.1f}k" if v >= 1000 else f"{v:.0f}"


def _range(r: dict) -> str:
    return f"{r['lo']:.0f}" if round(r["lo"]) == round(r["hi"]) else f"{r['lo']:.0f}–{r['hi']:.0f}"


def _pct(r: float) -> str:
    pct = round((r - 1) * 100, 1)  # the mark as the number shown, and as event_priority() ranks it
    mark = "▲" if pct >= SIGNIFICANT_PCT else "▼" if pct <= -SIGNIFICANT_PCT else "≈"
    text = f"{mark} {pct:+.1f}%"
    return f"**{text}**" if mark != "≈" else text


def _precision(p: str, labels: dict) -> str:
    return labels.get("precision", {}).get(p) or p.upper()


def _workload(c: dict, labels: dict) -> str:
    return f"{labels['scenario'].get(c['scenario'], c['scenario'])} {_precision(c['precision'], labels)}"


def _curve(c: dict, labels: dict) -> str:
    return (f"{labels['gpu'].get(c['gpu'], c['gpu'].upper())} {labels['framework'].get(c['framework'], c['framework'])}"
            f" ({SPEC_LABELS.get(c['spec'], c['spec'])})")


def _model(c: dict, multi: set[str]) -> str:
    """The model, with the release its curve ran when the model's page holds several."""
    if c["model"] in multi and c.get("releases"):
        return f"{c['model']} ({'/'.join(c['releases'])})"
    return c["model"]


def _order(models: list[dict]):
    rank = {m["name"]: i for i, m in enumerate(models)}
    gpu_rank = {g: i for i, g in enumerate(TRACKED_GPUS)}

    def key(c: dict) -> tuple:
        return (rank.get(c["model"], len(rank)), c["model"], c["scenario"], c["precision"], c["framework"],
                c["spec"], gpu_rank.get(c["gpu"], 9))
    return key


def _runs(change: dict, changelog: dict) -> str:
    """The InferenceX runs that made a changed curve's new points, named from its changelog."""
    c, old = change["curve"], change.get("old")
    old_ids = set(_ids(old)) if old else set()
    runs = sorted({p[4] for p in c["points"] if p[3] not in old_ids and p[4]})
    links = []
    for run in runs:
        url = (changelog.get(run) or {}).get("url") or c["runs"].get(run)
        name = (changelog.get(run) or {}).get("name") or f"run {run}"
        name = name.replace("\\", "\\\\").replace("|", "\\|").replace("[", "\\[").replace("]", "\\]")
        links.append(f"[{name}]({url})" if url else name)
    if old and old.get("images") != c.get("images"):
        links.append("image " + ", ".join(f"`{i}`" for i in old.get("images") or ["?"]) + " → "
                     + ", ".join(f"`{i}`" for i in c.get("images") or ["?"]))
    if old and old.get("releases") != c.get("releases"):
        links.append("release " + "/".join(old.get("releases") or ["?"]) + " → " + "/".join(c.get("releases") or ["?"]))
    if old and not links and _ids(old) == _ids(c):
        links.append("InferenceX revised these points in place")
    return "<br>".join(links) or "—"


def _ratio_text(r: float | None) -> str:
    return "none" if r is None else f"{r:.2f}×"


def _change_text(e: dict) -> str:
    """A change in a few words: by how much, or what came or went."""
    c, d = e["curve"], e.get("delta")
    if e["kind"] == "updated":
        return f"{_pct(d['ratio'])} at equal interactivity ({_range(d)} tok/s/user)" if d else \
            "changed; the old and new curves do not overlap"
    if e["kind"] == "new":
        return f"new curve, {len(c['points'])} points, peak {_num(_peak(c))} tok/s/GPU"
    return ("InferenceX no longer lists the model as current" if e.get("untracked")
            else "InferenceX deprecated the workload" if e.get("deprecated") else "no longer published")


def _gaps_text(e: dict) -> str:
    """The comparisons with B200 and B300 the change moved, as the report shows them."""
    moved = [g for g in e["gaps"] if _ratio_text(g["was"]) != _ratio_text(g["now"])]
    return "; ".join(f"MI355X vs {g['gpu'].upper()} {_ratio_text(g['was'])} → {_ratio_text(g['now'])}" for g in moved)


_REPO_LABELS = {_SGLANG: "sglang", _VLLM: "vllm", "SemiAnalysisAI/InferenceX": "InferenceX"}


def _pr_text(p: dict) -> str:
    label = f"{_REPO_LABELS.get(p['repo'], p['repo'])}#{p['number']}"
    text = f"[{label}](https://github.com/{p['repo']}/pull/{p['number']})"
    if p.get("title"):
        text += f" *{_esc(p['title'][:120].strip())}*"  # whoever opened the PR wrote it
    text += f" ({', '.join(x for x in (p.get('state'), p['role']) if x)}, {p['confidence']})"
    return text + (f": {p['note']}" if p.get("note") else "")


def _event_lines(e: dict, note: dict | None, labels: dict, multi: set[str], unasked: str = "") -> list[str]:
    c = e["curve"]
    head = f"- **{_model(c, multi)} · {_workload(c, labels)} · {_curve(c, labels)}**: {_change_text(e)}"
    gaps = _gaps_text(e)
    lines = [head + (f" · {gaps}" if gaps and not e["reasons"] else "")]
    if e["reasons"]:
        lines.append(f"  - *Ranked {e['priority']}:* " + "; ".join(e["reasons"]))
    if note:
        why = note.get("why")
        if why:
            lines.append(f"  - **Why** [{why['confidence']}]: {why['text']} *Against it:* {why['disconfirming']}")
        if note.get("prs"):
            lines.append("  - **PRs**: " + "; ".join(_pr_text(p) for p in note["prs"]))
        if note.get("todo"):
            lines.append(f"  - **To do**: {note['todo']}")
        if note.get("evidence"):
            lines.append("  - Evidence: " + " · ".join(f"[{i}]({u})" for i, u in enumerate(note["evidence"], 1)))
    elif unasked:
        lines.append(f"  - Not analysed: {unasked}.")
    return lines


def render_impact(evs: list[dict], analysis: dict | None, labels: dict, multi: set[str]) -> list[str]:
    """The changes by priority (``events()``), each with the analysis agent's notes where it wrote
    one on that very change: a note on a curve that changed again after the analysis is left out,
    and a change the agent was not asked about says why (past the day's limit, or not there yet
    when the analysis step read InferenceX)."""
    if not evs:
        return []
    notes = (analysis or {}).get("notes") or {}
    skipped = set((analysis or {}).get("skipped") or [])
    asked = set((analysis or {}).get("asked") or [])
    lines = ["## Perf impact", ""]
    if analysis and analysis.get("error"):
        lines += [agent_failure_notice("the analysis of today's changes (why, which PRs, what to do)", analysis["error"]), ""]
    elif analysis and analysis.get("summary"):
        lines += [f"**Today:** {analysis['summary']}", ""]
    lines += [
        f"Priority is set by code from the numbers: **high**, an MI355X curve down {HIGH_PCT:g}% or more at equal "
        "interactivity, MI355X falling behind B200 or B300 (from 1.00× or more to under it), or an MI355X curve "
        f"InferenceX no longer publishes; **medium**, an MI355X curve down {SIGNIFICANT_PCT:g}% or more, MI355X's "
        f"ratio to B200 or B300 down {HIGH_PCT:g}% or more or under 1.00× on a new comparison, or a B200 or B300 "
        f"curve MI355X is compared with up {HIGH_PCT:g}% or more; **low**, the rest."
        + (" *Why*, PRs and to-dos are the analysis agent's (Claude Code), with confidence labels; code read "
           "every PR it names or links." if analysis is not None else ""),
        "",
    ]
    stale = 0
    for level in PRIORITIES:
        tier = [e for e in evs if e["priority"] == level]
        if not tier:
            continue
        lines += ([f"<details><summary><b>Low priority ({len(tier)})</b></summary>", ""] if level == "low"
                  else [f"### {level.title()} priority ({len(tier)})", ""])
        for e in tier:
            note = notes.get(e["event"])
            if note and note.get("fp") != e["fp"]:
                note, stale = None, stale + 1
            unasked = ""
            if analysis is not None and not analysis.get("error") and e["event"] not in asked:
                unasked = (f"the agent is asked about at most {ANALYSIS_EVENTS_MAX} changes a day"
                           if e["event"] in skipped else "the change was not there yet when the analysis step read InferenceX")
            lines += _event_lines(e, note, labels, multi, unasked)
        lines += ["", "</details>", ""] if level == "low" else [""]
    if stale:
        lines += [f"{stale} of the agent's notes were on curves that changed again after its analysis, and are "
                  "left out.", ""]
    dropped = (analysis or {}).get("dropped") or []
    if dropped:
        lines += ["<details><summary>What code left out of the agent's notes</summary>", ""]
        lines += [f"- {_esc(_text(d, 300), line_start=True)}" for d in dropped[:30]] + ["", "</details>", ""]
    return lines


def _cell(text: str) -> str:
    """*text* as a table cell of plain words (``_esc()``), each of its lines on its own."""
    return "<br>".join(_esc(line) for line in text.split("\n"))


def _position_cell(c: dict | None) -> str:
    if not c:
        return "—"
    more = [t for t in (c["note"], f"was {c['was']:.2f}x" if c["was"] else "") if t]
    return f"**{c['ratio']:.2f}x**" + (f" ({_esc('; '.join(more))})" if more else "")


def render_position(rep: dict) -> list[str]:
    """SGLang on AMD chips (``perf_compare.sglang_position()``): the summary, then for each chip
    SGLang there against the chip's other engines and against SGLang and vLLM on the NVIDIA chips
    of its generation. ``perf_alert.py`` reads this section back."""
    lines = ["## SGLang on MI355X", ""]
    lines += [f"- {_esc(t, line_start=True)}" for t in rep["position_summary"]] or ["No result to compare."]
    lines.append("")
    for chip, name, rivals in perf_compare.SAME_GENERATION:
        rows = [r for r in rep["position"] if r["chip"] == chip]
        if not rows:
            if chip != AMD_GPU:
                lines += [f"{name} vs. {_and([n for _, n in rivals])}: InferenceX has no SGLang result on {name} yet.", ""]
            continue
        keys = [f"{k}|{fam}" for k, _ in rivals for fam, _ in perf_compare.RIVAL_ENGINES]
        heads = [f"{name} SGLang", f"vs. other engines<br>on {name}",
                 *(f"vs. {n}<br>{engine}" for _, n in rivals for _, engine in perf_compare.RIVAL_ENGINES)]
        lines += ["| " + " | ".join(heads) + " |", "|" + "---|" * len(heads)]
        for r in rows:
            cells = [_esc(f"{r['model']} {r['precision_name']}") + (" †" if r["drafters"] else ""),
                     *(_position_cell(r["cells"].get(k)) for k in (perf_compare.OTHER_ENGINES, *keys))]
            lines.append("| " + " | ".join(cells) + " |")
        lines.append("")
    if rep["position"]:
        lines += ["**How to read it:** agentic workload, token throughput per chip of SGLang on the AMD chip ÷ the other's, as "
                  "the geometric mean over the P90 interactivity range both were measured in. Above 1.00x SGLang on the AMD "
                  "chip is ahead. *Other engines*: the fastest of them at each interactivity, same precision. NVIDIA chips: "
                  "the nearest like-for-like results, same precision and number of nodes where there are any; what differs is "
                  "in brackets. —: no result to compare with."
                  + (" †: InferenceX calls this model's engines not comparable, as they use different speculative drafters."
                     if any(r["drafters"] for r in rep["position"]) else ""), ""]
    return lines


def render_compare(day: date, compare: dict, since: str, unread: list[str]) -> list[str]:
    """The every-engine comparison (``perf_compare.compare_report()``, in *compare* ``report``):
    what is new since the baseline's day *since*, MI355X against every other chip, every engine
    on AMD chips (the interactive page and each model's screenshot of it), and InferenceX's news.
    *unread*: the models InferenceX did not answer for, which it therefore leaves out."""
    rep = compare["report"]
    lines = [f"## Since last time ({since[5:10]})", ""]
    # InferenceX also revises published rows in place: a change with no new result.
    nothing = (f"No new results on MI355X since {since}, but published ones changed: see the table's last column."
               if any(r["since"]["changed"] for r in rep["rows"]) else f"Nothing new on MI355X since {since}.")
    lines += [f"- {_esc(b, line_start=True)}" for b in rep["bullets"]] or [nothing]
    lines += ["", "## MI355X vs. other chips", "",
              "On the agentic workload, each chip with its fastest engine: every engine, precision and deployment "
              "(single-node, multi-node, disaggregated) InferenceX publishes, previews included"
              + (f"; newest result {rep['data_date']}" if rep["data_date"] else "") + ".", ""]
    if unread:
        lines += ["Not in this comparison, as InferenceX did not answer for them: " + _esc(", ".join(unread)) + ".", ""]
    if rep["rows"]:
        heads = ["Model", "Compared at<br>P90 Interactivity", "Fastest engine<br>on MI355X", "SGLang vs. the<br>fastest engine",
                 *(f"vs. {name}" for _, name in perf_compare.COLUMN_CHIPS), "vs. another chip", "Since last time"]
        lines += ["| " + " | ".join(heads) + " |", "|" + "---|" * len(heads)]
        for r in rep["rows"]:
            c = r["cells"]
            cells = [r["model"] + (" ⚠" if r["since"]["warned"] else ""), c["x"], c["fastest"], c["sglang"],
                     *(c["chips"][k] for k, _ in perf_compare.COLUMN_CHIPS), c["others"], r["since"]["cell"]]
            lines.append("| " + " | ".join(_cell(x) for x in cells) + " |")
        lines += [
            "",
            "**How to read it:** every model is compared at one P90 interactivity (second column), by token "
            "throughput per chip. 1.20x under *vs. B200* means that MI355X with its fastest engine has 1.2 times the "
            "throughput per chip of B200 with its fastest engine; above 1, MI355X is ahead. ≥ or ≤: one of the two "
            "engines was only measured at a higher interactivity than this, so its real throughput can only be "
            "higher; ~: both were; —: no result reaches this interactivity. ⚠: see *Since last time* above. The last "
            f"column shows changes of {perf_compare.CHANGE_MIN_PCT:g}% or more in the value at this interactivity, of "
            "MI355X's engines and of the other chips, with the same marks when the value now (≥), the one before (≤) or "
            "both (~) are only a lower bound.",
            "",
            "Values between two measured points are estimates."
            + (" InferenceX marks results of " + _esc(_and(rep["previews"])) + " as a preview that may still change."
               if rep["previews"] else ""),
            "",
        ]
    else:
        lines += ["No tracked model has an MI355X result on the agentic workload.", ""]
    lines += ["## Every engine on AMD chips", "",
              (f"**[Open the interactive chart]({compare['page_url']})**: click *Download raw file* there and open the "
               "file in a browser, on a computer or a phone, to pick the model and add chips of other vendors."
               if compare.get("page_url") else "The interactive chart is not kept: a dry run without --out keeps no file."), "",
              "Below, each model's MI355X lines by engine, other AMD chips in light colours, and the SGLang (solid) and "
              "vLLM (dashed) lines of B300 and GB300, on a log scale; a thin dashed line with open markers is the last report's MI355X result where it "
              "changed. An open triangle at the compared interactivity is a value the table has only as a lower bound: "
              "the engine was only measured from where the dotted line ends.", ""]
    for shot in compare["shots"]:
        title = _esc(f"{shot['model']} · compared at {shot['x']:g} tok/s/user")
        lines += [f"### {title}", ""]
        lines += [f"![{title}]({shot['url']})" if shot.get("url") else f"No screenshot: {_esc(shot.get('error') or 'not taken')}.", ""]
    lines += [f"## InferenceX news (last {NEWS_DAYS} days, AMD or SGLang)", ""]
    news = compare["news"]
    if news is None:
        lines.append("InferenceX did not answer for its news.")
    elif not news:
        lines.append(f"No news of AMD or SGLang in the last {NEWS_DAYS} days.")
    for e in news or []:
        title = _esc(str(e.get("title") or "").strip() or "(untitled)")
        target = _link_target(str(e.get("anchor") or ""))
        link = f"[{title}]({_dest(target[0])})" if isinstance(target, tuple) else title
        lines.append(f"- {str(e['date'])[5:10]} · {_esc(str(e.get('tagLabel') or e.get('tag') or ''))} · {link}")
    return lines + [""]


def _and(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def render_report(day: date, data: dict, baseline: dict, found: list[dict], vs: dict, vs_before: dict,
                  charts: list[dict], images: dict[str, dict], urls: dict[str, str],
                  analysis: dict | None = None, compare: dict | None = None) -> str:
    """The issue body. *analysis* (``analysis_notes()``): the agent's notes to show under the
    changes, or the error that kept them out; None when no agent was asked. *compare*
    (``compare_part()``): the every-engine comparison, shown after them (``render_compare()``); None
    leaves it out, as in the report the analysis agent is given."""
    labels, models = data["labels"], data["models"]
    key = _order(models)
    multi = {m["name"] for m in models if len(m.get("dbKeys") or []) > 1}
    since = baseline["date"]
    baseline_note = (f"the report of {since}" if baseline.get("source") != "inferencex"
                     else f"InferenceX as of {since} (first report)" if baseline.get("first")
                     else f"InferenceX as of {since} (no saved report before {day})")
    lines = [
        f"# InferenceX Daily Report — {day.isoformat()}",
        "",
        f"SemiAnalysis [InferenceX]({INFERENCEX}) curves of MI355X, B200 and B300 with SGLang and vLLM "
        "(aggregated serving, every precision and speculative-decoding method published), for InferenceX's "
        "current " + ", ".join(m["name"] for m in models) + f". Changes since {baseline_note}.",
        "",
        "Throughput is tokens/s per GPU. *At equal interactivity* is the geometric mean of the throughput "
        "ratio over the interactivity range (tok/s/user: P90 for agentic workloads) both Pareto frontiers "
        "cover, shown after it.",
        "",
    ]
    if data["unread"]:
        lines += ["> [!WARNING]", "> InferenceX did not answer for " + ", ".join(data["unread"])
                  + ": its curves are as in the last report.", ""]

    if compare is not None:
        lines += render_position(compare["report"])
    lines += render_impact(events(found, vs, vs_before, key), analysis, labels, multi)
    if compare is not None:
        lines += render_compare(day, compare, since, data["unread"])
    lines += [f"## Changes since {since}", ""]
    updated = sorted((c for c in found if c["kind"] == "updated"), key=lambda c: key(c["curve"]))
    if updated:
        lines += [
            "| Model | Workload | Curve | Throughput at equal interactivity | Peak tok/s/GPU | Points | What ran |",
            "|---|---|---|---|---|---|---|",
        ]
        for ch in updated:
            c, o, d = ch["curve"], ch["old"], ch["delta"]
            delta = f"{_pct(d['ratio'])} · {_range(d)}" if d else "curves do not overlap"
            lines.append(
                f"| {_model(c, multi)} | {_workload(c, labels)} | {_curve(c, labels)} | {delta} "
                f"| {_num(_peak(o))} → {_num(_peak(c))} | {len(o['points'])} → {len(c['points'])} "
                f"| {_runs(ch, data.get('changelog') or {})} |")
        lines.append("")
    new = sorted((c for c in found if c["kind"] == "new"), key=lambda c: key(c["curve"]))
    if new:
        lines += ["**New curves:**", ""]
        lines += [f"- {_model(c['curve'], multi)} {_workload(c['curve'], labels)}: {_curve(c['curve'], labels)}, "
                  f"{len(c['curve']['points'])} points, peak {_num(_peak(c['curve']))} tok/s/GPU "
                  f"({c['curve']['date']})" for c in new]
        lines.append("")
    gone = sorted((c for c in found if c["kind"] == "gone"), key=lambda c: key(c["curve"]))
    if gone:
        lines += ["**No longer in the report:**", ""]
        lines += [f"- {_model(c['curve'], multi)} {_workload(c['curve'], labels)}: {_curve(c['curve'], labels)} ("
                  + ("InferenceX no longer lists the model as current" if c["untracked"]
                     else "InferenceX deprecated the workload" if c.get("deprecated")
                     else "InferenceX no longer publishes the curve") + ")" for c in gone]
        lines.append("")
    if not (updated or new or gone):
        lines += [f"No tracked curve changed since {since}.", ""]

    lines += [
        "## MI355X vs B200 / B300",
        "",
        "MI355X's throughput per GPU ÷ the NVIDIA GPU's at equal interactivity, on the same framework, "
        "precision and speculative decoding. Above 1.00× MI355X is ahead. *was* is the last report's. "
        "On a model page of several releases, the model names MI355X's curve's release, and a cell the "
        "NVIDIA GPU's where it differs.",
        "",
        "| Model | Workload | Framework | vs B200 | vs B300 |",
        "|---|---|---|---|---|",
    ]
    amd = {group_key(c): c for c in data["curves"].values() if c["gpu"] == AMD_GPU}
    for g in sorted(vs, key=lambda g: key({"model": g[0], "scenario": g[1], "precision": g[2],
                                           "framework": g[3], "spec": g[4], "gpu": AMD_GPU})):
        cells = []
        for gpu in NVIDIA_GPUS:
            r, before = vs[g].get(gpu), (vs_before.get(g) or {}).get(gpu)
            if not r:
                cells.append("—")
                continue
            cell = f"**{r['ratio']:.2f}×** · {_range(r)}"
            if g[0] in multi and r["releases"][0] != r["releases"][1]:
                cell += f" · {labels['gpu'].get(gpu, gpu.upper())} {r['releases'][1]}"
            if before and f"{before['ratio']:.2f}" != f"{r['ratio']:.2f}":
                pair = tuple(before.get("releases") or ())
                cell += (f" (was {before['ratio']:.2f}×)" if g[0] not in multi or pair == tuple(r["releases"])
                         else f" (was {before['ratio']:.2f}×, {pair[0]} vs {pair[1]})")
            cells.append(cell)
        model, scenario, precision, framework, spec = g
        model = _model(amd[g], multi) if g in amd else model
        lines.append(f"| {model} | {labels['scenario'].get(scenario, scenario)} {_precision(precision, labels)} "
                     f"| {labels['framework'].get(framework, framework)} ({SPEC_LABELS.get(spec, spec)}) "
                     f"| {cells[0]} | {cells[1]} |")
    lines.append("")

    lines += ["## Charts", "",
              "InferenceX's own chart: throughput per GPU against interactivity, Pareto frontiers, "
              "aggregated serving. InferenceX draws SGLang and vLLM curves on separate charts.", ""]
    missing = [ch for ch in charts if ch["path"] not in urls]
    if missing:
        lines += ["> [!WARNING]", f"> {len(missing)} of {len(charts)} charts have no screenshot; "
                  "each links to the live chart.", ""]
    for ch in charts:
        title = (f"{ch['model']} · {labels['scenario'].get(ch['scenario'], ch['scenario'])} · "
                 f"{_precision(ch['precision'], labels)} · {labels['framework'].get(ch['framework'], ch['framework'])}")
        lines += [f"### {title}", ""]
        if ch["path"] in urls:
            lines += [f"![{title}]({urls[ch['path']]})", ""]
        else:
            lines += [f"No screenshot: {(images.get(ch['path']) or {}).get('error') or 'not taken'}.", ""]
        lines += [f"[Open on InferenceX]({ch['url']}) · newest curve {ch['date']}", ""]

    lines += ["<details><summary>Every tracked curve</summary>", "",
              "| Model | Workload | Curve | Points | Peak tok/s/GPU | Newest run | Image |", "|---|---|---|---|---|---|---|"]
    for c in sorted(data["curves"].values(), key=key):
        lines.append(f"| {_model(c, multi)} "
                     f"| {_workload(c, labels)} | {_curve(c, labels)} | {len(c['points'])} | {_num(_peak(c))} "
                     f"| {c['date']} | {', '.join(f'`{i}`' for i in c['images'])} |")
    lines += ["", "</details>", "",
              "<sub>Written by `scripts/perf_report.py` from InferenceX's public API: the numbers and priorities "
              "by code" + (", the *Why*, PRs and to-dos by the analysis agent, checked by code"
                           if analysis is not None else " only") + ". Data: SemiAnalysis InferenceX."
              + (" Our charts and the every-engine comparison are drawn by this bot from InferenceX's data, not by "
                 "InferenceX; InferenceX itself draws each engine family on a separate chart." if compare is not None
                 else "") + "</sub>"]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# The analysis agent
# ---------------------------------------------------------------------------

def _source_text(image: str) -> str:
    s = image_source(image)
    if s is None:
        return "a custom tag: its digest is its only identity"
    if s["kind"] == "rocm-nightly":
        day = f"{s['ref'][:4]}-{s['ref'][4:6]}-{s['ref'][6:]}"
        head = f"{s['repo']}'s {s['rocm']} ROCm nightly of {day}"
        if not s.get("workflow"):
            return f"{head}: main as that day's scheduled image build had it"
        if s["exact"]:
            return f"{head}: main at the `head_sha` of that day's scheduled `{s['workflow']}` run"
        return (f"{head}: main as that day's scheduled `{s['workflow']}` run cloned it in its build job, at or "
                "after the run's `head_sha` (the job's log has when)")
    return f"{s['repo']} {s['kind']} `{s['ref']}`"


def _points_text(c: dict) -> str:
    return "; ".join(f"c{p[2]} {p[0]:g} → {p[1]:g}" for p in sorted(c["points"], key=lambda p: (p[0], p[3])))


def events_context(evs: list[dict], data: dict, baseline: dict, day: date) -> str:
    """``events.md`` for the analysis agent: each change it is asked about, with everything code
    knows of it (the numbers, why code ranked it, the comparisons it moved, the InferenceX runs and
    their changelog entries, the images and releases and what their tags say of the code)."""
    labels, changelog = data["labels"], data.get("changelog") or {}
    multi = {m["name"] for m in data["models"] if len(m.get("dbKeys") or []) > 1}
    lines = [f"# Changes of {day.isoformat()}, since {baseline['date']}", "",
             "Highest priority first (code's ranking). Points are `c<concurrency> <interactivity tok/s/user> → "
             "<throughput tok/s/GPU>`, by interactivity.", ""]
    for e in evs:
        c, o = e["curve"], e.get("old")
        lines += [f"## {e['id']} · {e['priority']} · {_model(c, multi)} · {_workload(c, labels)} · {_curve(c, labels)}", "",
                  f"- Change: {e['kind']}, {_change_text(e).replace('**', '')}"
                  + (f"; peak {_num(_peak(o))} → {_num(_peak(c))} tok/s/GPU; {len(o['points'])} → "
                     f"{len(c['points'])} points" if o else "")]
        if e["reasons"]:
            lines.append(f"- Ranked {e['priority']} by code: " + "; ".join(e["reasons"]))
        for g in e["gaps"]:
            lines.append(f"- MI355X vs {g['gpu'].upper()}: {_ratio_text(g['was'])} → {_ratio_text(g['now'])}")
        lines.append(f"- Release: {'/'.join(c.get('releases') or ['?'])}"
                     + (f" (was {'/'.join(o.get('releases') or ['?'])})" if o and o.get("releases") != c.get("releases") else ""))
        old_images, new_images = (o or {}).get("images") or [], c.get("images") or []
        lines.append("- Image: " + (", ".join(f"`{i}`" for i in old_images) + " → " if o and old_images != new_images else "")
                     + (", ".join(f"`{i}`" for i in new_images) or "?") + (" (unchanged)" if o and old_images == new_images else ""))
        for i in dict.fromkeys([*(old_images if o and old_images != new_images else []), *new_images]):
            lines.append(f"  - `{i}`: {_source_text(i)}")
        if len(old_images) == 1 and len(new_images) == 1 and compare_url(old_images[0], new_images[0]):
            lines.append(f"  - Code range: {compare_url(old_images[0], new_images[0])}")
        old_ids = set(_ids(o)) if o else set()
        runs = sorted({p[4] for p in c["points"] if p[3] not in old_ids and p[4]}) if e["kind"] != "gone" else []
        if runs:
            lines.append("- InferenceX runs that made the new points:")
        for run in runs:
            info = changelog.get(run) or {}
            url = info.get("url") or c["runs"].get(run) or ""
            lines.append(f"  - {info.get('name') or 'run ' + run}: {url}")
            for ch in info.get("changes") or []:
                lines.append(f"    - InferenceX PR {ch['pr'] or '(none)'}; base `{ch['base']}`, head `{ch['head']}`; "
                             f"config keys {', '.join(ch['keys']) or '?'}: {ch['description']}")
        if e["kind"] == "updated" and not runs:
            lines.append("- No new run: InferenceX revised these points in place")
        lines.append(f"- Newest curve date: {c['date']}")
        if o:
            lines.append(f"- Points before: {_points_text(o)}")
        lines += [f"- Points {'after' if e['kind'] != 'gone' else 'last published'}: {_points_text(c)}", ""]
    return "\n".join(lines)


def image_day(image: str) -> date | None:
    """The day in an image's tag (a nightly's ``-YYYYMMDD``), or None."""
    m = re.search(r"-(20\d{2})(\d{2})(\d{2})(?:-[0-9a-f]{7,40})?$", image or "")
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None
    except ValueError:
        return None


def history_since(evs: list[dict], day: date) -> date | None:
    """How far back the sglang clone must reach for every image range of *evs*: a day before the
    oldest dated image they ran, at most ``HISTORY_DAYS_MAX`` back; None when none is dated."""
    days = [d for e in evs for c in (e.get("old"), e["curve"]) if c for i in c.get("images") or []
            if (d := image_day(i))]
    return max(min(days) - timedelta(days=1), day - timedelta(days=HISTORY_DAYS_MAX)) if days else None


def _git_path(repo: Path, name: str) -> Path:
    import subprocess
    r = subprocess.run(["git", "rev-parse", "--git-path", name], cwd=repo, capture_output=True, text=True, timeout=60)
    return repo / r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else repo / ".git" / name


def _stop_group(proc, kill: bool = False) -> None:
    """SIGTERM (SIGKILL with *kill*) to the process group *proc* leads (it was started in a session
    of its own), so git's helpers (``git-remote-https``, ``index-pack``) stop with it; to *proc*
    alone where there are no process groups."""
    import signal
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL if kill else signal.SIGTERM)
        else:
            (proc.kill if kill else proc.terminate)()
    except OSError:
        pass  # gone already


def deepen_clone(repo: Path, since: date) -> None:
    """Fetch main back to 00:00 UTC of *since* into the shallow clone, once, before the agent
    starts: the agent may run no git command that changes the clone. Decided from main's own
    history (HEAD, as ``ensure_sglang_repo()`` left it): nothing when it already has a commit
    from before that time, as a ``--shallow-since`` would then cut it back; when it has none,
    everything it has is newer, so the fetch only adds. A failed fetch leaves the clone as it
    was. One past ``DEEPEN_TIMEOUT_SECS`` gets SIGTERM, so git removes its lock (a stale
    ``shallow.lock`` would stop every later fetch of the runner's clone), then SIGKILL; both go to
    git's whole process group, and every wait has a bound. The agent then uses the compare API for
    what the clone does not have."""
    import subprocess
    import tempfile
    cutoff = f"{since:%Y-%m-%d}T00:00:00Z"
    try:
        if not _git_path(repo, "shallow").exists():
            return  # the whole history is there
        r = subprocess.run(["git", "rev-list", "-1", f"--before={cutoff}", "HEAD"], cwd=repo, capture_output=True,
                           text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("deepening the sglang clone to %s: %s", since, e)
        return
    if r.returncode:
        log.warning("deepening the sglang clone to %s: %s", since, r.stderr.strip()[:300])
        return
    if r.stdout.strip():
        return  # main reaches back that far already
    # git's messages go to a file: a pipe that a helper kept open would hold up the wait.
    with tempfile.TemporaryFile() as err:
        try:
            proc = subprocess.Popen(["git", "fetch", "--quiet", f"--shallow-since={cutoff}", "origin", "main"],
                                    cwd=repo, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                                    start_new_session=True)
        except OSError as e:
            log.warning("deepening the sglang clone to %s: %s", since, e)
            return
        try:
            proc.wait(timeout=DEEPEN_TIMEOUT_SECS)
        except subprocess.TimeoutExpired:
            for kill in (False, True):
                _stop_group(proc, kill)
                try:
                    proc.wait(timeout=30)
                    break
                except subprocess.TimeoutExpired:
                    continue
            if proc.poll() is not None:  # git is gone: nothing else holds its lock
                _git_path(repo, "shallow.lock").unlink(missing_ok=True)
            log.warning("deepening the sglang clone to %s: stopped after %d s", since, DEEPEN_TIMEOUT_SECS)
            return
        if proc.returncode:
            err.seek(0)
            log.warning("deepening the sglang clone to %s: %s", since,
                        err.read(4096).decode(errors="replace").strip()[:300])


def run_analysis_agent(context: dict[str, str], day: str, since: str, history: date | None = None) -> dict | None:
    """The analysis agent's raw JSON, or None when it gave no readable block. Runs in the runner's
    sglang clone, first deepened back to *history* (``history_since()``), so ``git log`` over an
    image's range costs no API call."""
    from utils import claude_code_analyze, ensure_sglang_repo
    prompt = ("Task: InferenceX Daily Analysis\n"
              f"Date: {day}\nSince: {since}\n"
              + "".join(f"Context: .ci-context/{name}\n" for name in context)
              + "Source: current directory\nGitHub API: gh-read (token $GH_PAT)")
    repo = ensure_sglang_repo()
    if history:
        deepen_clone(repo, history)
    text = claude_code_analyze(prompt=prompt, work_dir=repo, context_files=context,
                               max_turns=int(os.environ.get("AGENT_MAX_TURNS", "200")),
                               timeout_secs=int(os.environ.get("PERF_ANALYSIS_TIMEOUT_SECS", str(ANALYSIS_TIMEOUT_SECS))),
                               output_must_contain="```json inferencex-analysis")
    if text and "\n*Note: agent timed out after " in text:  # a draft from before the kill, not its answer
        raise RuntimeError("the analysis agent timed out")
    return parse_analysis(text)


def parse_analysis(text: str) -> dict | None:
    """The last ``json inferencex-analysis`` block of the agent's output, or None."""
    blocks = re.findall(r"```json[ \t]+inferencex-analysis[ \t]*\n(.*?)^```", text or "", re.DOTALL | re.MULTILINE)
    if not blocks:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(blocks[-1].strip())
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


# A GitHub page and nothing after it, as the CI report's evidence, and a comparison of two refs.
_EVIDENCE_RE = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/(?:actions/runs/\d+(?:/attempts/\d+)?(?:/job/\d+)?"
                          r"(?:#step:\d+:\d+)?|pull/\d+(?:/files)?|commit/[0-9a-f]{7,40}"
                          r"|compare/[\w./^~-]+\.\.\.[\w./^~-]+|blob/[\w./-]+(?:#L\d+(?:-L\d+)?)?)$", re.ASCII)
EVIDENCE_URL_MAX = 300


def _confidence(value) -> str | None:
    conf = str(value or "").strip("[]` ").upper()
    return conf if conf in CONFIDENCE_ORDER else None


def _redact(value):
    """Every string of the agent's answer (keys too) with tokens and keys taken out
    (``redact_secrets()``): nothing it read from its runner reaches the artifact or the issue."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, list):
        return [_redact(v) for v in value]
    if isinstance(value, dict):
        return {_redact(k) if isinstance(k, str) else k: _redact(v) for k, v in value.items()}
    return value


def validate_analysis(raw, ids: set[str]) -> tuple[dict | None, list[str]]:
    """The agent's notes with every field checked, as the CI report's are: only changes the agent
    was shown, known confidence labels (``FACT`` or ``HIGH`` with no evidence link is ``MEDIUM``),
    evidence as GitHub links, PRs as numbers, no PR more certain than the cause it backs, a cause
    PR only with a cause, at most ``PRS_PER_EVENT`` each. Priority words are not a field: the
    agent sets none. Returns (notes, what was left out and why); None when they are not notes."""
    if not isinstance(raw, dict) or not isinstance(raw.get("events"), dict):
        return None, ["the analysis has no events object"]
    raw = _redact(raw)
    dropped: list[str] = []
    out = {"summary": _text(raw.get("summary"), 900), "events": {}}
    for eid, note in raw["events"].items():
        if eid not in ids or not isinstance(note, dict):
            dropped.append(f"{eid}: not a change the agent was asked about")
            continue
        n: dict = {"todo": _text(note.get("todo"), 600)}
        ev = note.get("evidence")
        n["evidence"] = [e for e in ev if isinstance(e, str) and len(e) <= EVIDENCE_URL_MAX and _EVIDENCE_RE.match(e)
                         and isinstance(_link_target(e), tuple)][:8] if isinstance(ev, list) else []
        why = note.get("why") if isinstance(note.get("why"), dict) else {}
        if why.get("text"):
            conf = _confidence(why.get("confidence"))
            if conf is None:
                dropped.append(f"{eid}: confidence {str(why.get('confidence'))[:20]!r} is SPECULATION")
                conf = "SPECULATION"
            if conf in ("FACT", "HIGH") and not n["evidence"]:
                dropped.append(f"{eid}: a {conf} cause with no evidence link is MEDIUM")
                conf = "MEDIUM"
            n["why"] = {"confidence": conf, "text": _text(why.get("text")),
                        "disconfirming": _text(why.get("disconfirming"), 400) or "none found"}
        prs, seen = [], set()
        for p in note.get("prs") if isinstance(note.get("prs"), list) else []:
            ref = _pr_ref(p, _SGLANG)
            p = p if isinstance(p, dict) else {}
            if ref is None:
                dropped.append(f"{eid}: {str(p)[:80]} names no PR")
                continue
            role = p.get("role") if p.get("role") in PR_ROLES else "related"
            if role == "cause" and not n.get("why"):
                dropped.append(f"{eid}: {ref['repo']}#{ref['number']} as the cause, with no cause given")
                continue
            if (ref["repo"], ref["number"]) in seen:
                continue
            seen.add((ref["repo"], ref["number"]))
            conf = _confidence(p.get("confidence")) or "SPECULATION"
            if n.get("why"):  # never more certain than the cause it backs
                conf = CONFIDENCE_ORDER[max(CONFIDENCE_ORDER.index(conf), CONFIDENCE_ORDER.index(n["why"]["confidence"]))]
            prs.append({**ref, "role": role, "confidence": conf, "note": _text(p.get("note"), 300)})
        if len(prs) > PRS_PER_EVENT:
            dropped.append(f"{eid}: {len(prs) - PRS_PER_EVENT} PRs over {PRS_PER_EVENT}")
        n["prs"] = prs[:PRS_PER_EVENT]
        out["events"][eid] = {k: v for k, v in n.items() if v}
    return out, dropped


def _read_pr(token: str, repo: str, number: int) -> dict | str:
    """A PR's title and state (merged, open, draft, closed), or why it is not shown."""
    try:
        resp = gh_get(f"https://api.github.com/repos/{repo}/pulls/{number}", headers=gh_headers(token))
    except GH_RETRY_ERRORS as e:
        return f"could not be read ({type(e).__name__})"
    if resp.status_code == 404:
        return "no such PR"
    if not resp.ok:
        return f"could not be read (HTTP {resp.status_code})"
    pull = resp.json()
    state = ("merged" if pull.get("merged_at") else "draft" if pull.get("draft") and pull.get("state") == "open"
             else pull.get("state") or "")
    return {"title": _text(pull.get("title"), 200), "state": state}


class _PRReader:
    """Each PR read once (``_read_pr()``), at most ``ANALYSIS_PRS_MAX`` a report: a dict (its
    title and state), or a string saying why it is not shown."""

    def __init__(self, token: str):
        self.token, self.read = token, {}

    def __call__(self, repo: str, number: int) -> dict | str:
        ref = (repo, number)
        if ref not in self.read:
            self.read[ref] = ("not checked: no GitHub token" if not self.token
                              else f"not checked: more than {ANALYSIS_PRS_MAX} PRs" if len(self.read) >= ANALYSIS_PRS_MAX
                              else _read_pr(self.token, repo, number))
        return self.read[ref]


# Agent text is plain text (R5: the agent reads text anyone can write). Code escapes every
# character Markdown or GitHub would act on, and makes only two things of it: a code span (shown
# as code, in a code span of code's own) and a link code checked: a Markdown link or bare URL to a
# GitHub or InferenceX page (``_link_target()``; a PR's or issue's read first), and an
# ``owner/repo#N`` reference (read first). The rest is words: no HTML, emphasis, image or table,
# and nothing GitHub would link or notify (``#N``, ``GH-N``, ``@``, a URL, ``www.``, an entity).
_CODE_SPAN = r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)"
_CODE_RE = re.compile(_CODE_SPAN)
_AGENT_TEXT_RE = re.compile(
    r"(?P<code>(?<!`)(?P<ticks>`+)(?!`)(?P<body>.+?)(?<!`)(?P=ticks)(?!`))"
    r"|\[(?P<label>(?:[^\[\]]|\[[^\[\]]*\])*)\]\(\s*(?:<(?P<adest>[^<>\s]*)>|(?P<dest>[^\s()<>]*))(?:\s+\"[^\"]*\")?\s*\)"
    r"|(?P<url>(?i:https?)://[^\s<>()\[\]`'\"\\]+)"
    r"|(?<![\w./-])(?P<short>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(?P<short_n>\d+)(?![\w-])",
    re.ASCII)
_LINK_HOSTS = ("github.com", urlsplit(INFERENCEX).netloc)
_NUMBER_RE = re.compile(r"[0-9]+(?:\.(?:diff|patch))?")  # ASCII digits: int() reads others too
# What words call a PR, as a reader sees them (_plain()): a #N however it is qualified
# (owner/repo#N, vllm#N), GH-N, PR N, pull request N, and a PR's path in any URL or none.
_NAMES_PR_RE = re.compile(r"(?i)#\s*\d|(?<![a-z0-9])gh\s*[-\u2010-\u2015]\s*\d"
                          r"|\b(?:pr|pull\s*request)\s*[-#:]?\s*\d|\b(?:pull|pulls|issues)/+\d")


def _esc(text: str, line_start: bool = False) -> str:
    """*text* as plain words on GitHub: every character Markdown reads escaped (``&`` too, so no
    entity becomes one), and a zero-width space where GitHub would make a link or a mention.
    *line_start*: the text begins a Markdown line (after a list marker): no list marker of its own."""
    text = text.replace("&lt;!--", "<!--").replace("--&gt;", "-->")  # what _text() did: escaped below
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = re.sub(r"([\\`*_\[\]~|!$#])", r"\\\1", text)
    if line_start:
        text = re.sub(r"^(?:([-+=])|(\d+)([.)]))", lambda m: f"\\{m[1]}" if m[1] else f"{m[2]}\\{m[3]}", text)
    text = re.sub(r"#(?=\d)", "#\u200b", text)
    text = re.sub(r"(?i)(?<![a-z0-9])(gh)-(?=\d)", "\\1-\u200b", text)
    text = re.sub(r":(?=//)", ":\u200b", text)
    text = re.sub(r"(?i)(www)\.", "\\1\u200b.", text)
    return re.sub("@(?!\u200b)", "@\u200b", text)


def _code(body: str) -> str:
    """*body* as a code span: GitHub shows it as it is, and links nothing in it."""
    fence = "`" * (max((len(r) for r in re.findall("`+", body)), default=0) + 1)
    pad = " " if body[:1] in ("`", " ") or body[-1:] in ("`", " ") else ""
    return f"{fence}{pad}{body}{pad}{fence}"


def _split_code(text: str) -> list[tuple[str, str]]:
    """*text* as ``("text", words)`` and ``("code", body)`` pieces."""
    out, pos = [], 0
    for m in _CODE_RE.finditer(text):
        out += [("text", text[pos:m.start()]), ("code", m.group(2))]
        pos = m.end()
    return out + [("text", text[pos:])]


def _render(pieces: list[tuple]) -> str:
    """Markdown of ``("text", words)``, ``("code", body)`` and ``("link", pieces, url)`` pieces.
    Adjacent words are escaped as one (``_esc()`` sees a ``#`` and its number, or ``https`` and
    its ``://``, together), and nothing two pieces put side by side reads as one: no backtick
    run across them (a code span's fence would pair with its neighbour's)."""
    merged: list[tuple] = []
    for piece in pieces:
        if piece[0] == "text" and merged and merged[-1][0] == "text":
            merged[-1] = ("text", merged[-1][1] + piece[1])
        elif piece[0] != "text" or piece[1]:
            merged.append(piece)
    out = ""
    for piece in merged:
        md = (_esc(piece[1]) if piece[0] == "text" else _code(piece[1]) if piece[0] == "code"
              else f"[{_render(piece[1])}]({_dest(piece[2])})")
        out += ("\u200b" if out.endswith("`") and md.startswith("`") else "") + md
    return out


def _link_target(url: str) -> tuple[str, tuple[str, int] | None] | str:
    """Where a link may lead: ``(the URL as code writes it, (repo, number) of the PR or issue it
    is on or None)`` for an https page of GitHub or InferenceX with a plain path (no ``.`` or
    ``..`` segment and no ``%``, which a browser or GitHub could read as another path); a page
    under a PR's or issue's (``/pull/N``, ``/issues/N``, ``.diff``, ``/files``) is that PR's, and
    ``/pull/`` or ``/issues/`` with anything but a number after it is refused. A list or search
    (``/pulls``, ``/pulls/N``, ``/issues?q=``) is a page like any other. Else why not."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "not a URL"
    host = parts.netloc.lower()
    if parts.scheme.lower() != "https" or host not in _LINK_HOSTS:
        return "not GitHub or InferenceX"
    segments = parts.path.split("/")[1:]
    if "\\" in url or "%" in parts.path or any(seg in (".", "..") for seg in segments) or "" in segments[:-1]:
        return "not a plain path"
    pr, path = None, parts.path
    if host == "github.com" and len(segments) >= 4 and segments[2].lower() in ("pull", "issues"):
        if not _NUMBER_RE.fullmatch(segments[3]):
            return "not a PR number"
        pr = (f"{segments[0]}/{segments[1]}", int(re.match(r"[0-9]+", segments[3]).group()))
        path = "/" + "/".join([*segments[:2], segments[2].lower(), *segments[3:]])  # /Pull/3: GitHub's /pull/3
    return urlunsplit(("https", host, path, parts.query, parts.fragment)), pr


def _dest(url: str) -> str:
    """A checked URL as a Markdown link destination: nothing in it Markdown reads."""
    return quote(url, safe="/:?#=&%-._~+,;!$*'@").replace("&", "&amp;")


def _plain(text: str) -> str:
    """*text* as a reader sees it: compatibility forms folded (a fullwidth ``＃`` is ``#``) and
    invisible characters (format characters such as a zero-width space or a soft hyphen, and the
    blank fillers) left out."""
    return "".join(c for c in unicodedata.normalize("NFKC", text)
                   if unicodedata.category(c) != "Cf" and c not in "\u034f\u115f\u1160\u3164")


def _names_pr(words: str) -> bool:
    """Whether a reader would take *words* to name a PR (``_NAMES_PR_RE``)."""
    return bool(_NAMES_PR_RE.search(_plain(words)))


def _only_ref(words: str, canon: str, pr: tuple[str, int]) -> bool:
    """Whether *words* say nothing but the PR *pr* that their link to *canon* opens: its
    reference or its URL, which code's own reference then says alone."""
    repo, n = pr[0].lower(), pr[1]
    short = {k.lower(): v for k, v in _REPO_LABELS.items()}.get(repo, repo.split("/")[-1])
    urls = (canon, f"https://github.com/{repo}/pull/{n}")
    forms = {f"{repo}#{n}", f"#{n}", f"{short.lower()}#{n}", f"gh-{n}", *(u.lower() for u in urls),
             *(u.split("://", 1)[1].lower() for u in urls)}
    return _plain(words).strip().strip("`").strip().lower() in forms


def _safe_text(text: str, reader: _PRReader, dropped: list[str]) -> str:
    """Agent *text* as Markdown safe to publish (R5): words, code spans, and the links code made
    of its links to GitHub and InferenceX (``_render()``). A link to a PR or issue that is not on
    GitHub, or could not be read, is words with why; a link anywhere else is its words; each is
    in *dropped*. Code's own ``owner/repo#N`` is the text of every link to a PR, with the
    agent's words beside it (unless they say only that), so no PR a reader sees named is one
    the link does not open; a link elsewhere keeps the agent's words unless they name a PR
    (``_names_pr()``), which then go beside it too, read like any others."""
    def unread(repo: str, number: int) -> str | None:
        info = reader(repo, number)
        if isinstance(info, str):
            dropped.append(f"the link to {repo}#{number}: {info}")
            return info
        return None

    def link(url: str, label: str | None) -> list[tuple]:
        target = _link_target(url)
        if isinstance(target, str):
            dropped.append(f"a link to {url[:100]}: {target}")
            return tokens(label) if label else [("text", url)]
        canon, pr = target
        if pr:
            ref, why = f"{pr[0]}#{pr[1]}", unread(*pr)
            words = tokens(label) if label and not _only_ref(label, canon, pr) else []
            if why:
                return words + [("text", f" ({ref}: {why})" if words else f"{ref} ({why})")]
            own = [("link", [("text", ref)], canon)]
            return words + [("text", " (")] + own + [("text", ")")] if words else own
        own = [("link", [("code", canon.split("://", 1)[1])], canon)]
        if not label:
            return own
        if _names_pr(label):
            return tokens(label) + [("text", " (")] + own + [("text", ")")]
        return [("link", _split_code(label), canon)]

    def pieces(m) -> list[tuple]:
        if m.group("code"):
            return [("code", m.group("body"))]
        if m.group("short"):
            repo, number = m.group("short"), int(m.group("short_n"))
            if any(part in (".", "..") for part in repo.split("/")):
                return [("text", m.group(0))]
            why = unread(repo, number)
            ref = f"{repo}#{number}"
            return ([("text", f"{ref} ({why})")] if why
                    else [("link", [("text", ref)], f"https://github.com/{repo}/pull/{number}")])
        if m.group("url"):
            url = m.group("url")
            tail = url[len(url.rstrip(".,;:!?*_~")):]
            return link(url[:len(url) - len(tail)], None) + [("text", tail)]
        return link(m.group("adest") if m.group("adest") is not None else m.group("dest"), m.group("label"))

    def tokens(text: str) -> list[tuple]:
        out, pos = [], 0
        for m in _AGENT_TEXT_RE.finditer(text):
            out += [("text", text[pos:m.start()])] + pieces(m)
            pos = m.end()
        return out + [("text", text[pos:])]

    return _render(tokens(text or ""))


def check_prs(notes: dict[str, dict], token: str, reader: _PRReader | None = None) -> tuple[dict[str, dict], list[str]]:
    """The notes with each PR as GitHub has it (its title and state), and every other link to a
    PR read too (in the cause, to-do and PR notes, and the evidence), the text made safe to
    publish (``_safe_text()``). A PR that does not exist, or that could not be read (no token, an
    error, more than ``ANALYSIS_PRS_MAX`` PRs), is left out, and a link to it is unlinked: the
    report links no PR code did not see (R5). A ``FACT`` or ``HIGH`` cause left with no evidence
    link is ``MEDIUM`` again, and no PR is more certain than its cause."""
    reader = reader or _PRReader(token)
    out, dropped = {}, []
    for key, n in notes.items():
        kept = []
        for p in n.get("prs") or []:
            info = reader(p["repo"], p["number"])
            if isinstance(info, str):
                dropped.append(f"{p['repo']}#{p['number']}: {info}")
            else:
                kept.append({**p, **info, "note": _safe_text(p.get("note") or "", reader, dropped)})
        m = {k: v for k, v in n.items() if k != "prs"}
        if isinstance(m.get("why"), dict):
            m["why"] = {**m["why"], **{f: _safe_text(m["why"][f], reader, dropped)
                                       for f in ("text", "disconfirming") if m["why"].get(f)}}
        if m.get("todo"):
            m["todo"] = _safe_text(m["todo"], reader, dropped)
        if m.get("evidence"):
            ok = []
            for url in m["evidence"]:
                target = _link_target(url)
                pr = target[1] if isinstance(target, tuple) else None
                info = reader(*pr) if pr else None
                if isinstance(target, str):
                    dropped.append(f"the evidence link {url[:100]}: {target}")
                elif isinstance(info, str):
                    dropped.append(f"the evidence link to {pr[0]}#{pr[1]}: {info}")
                else:
                    ok.append(target[0])
            m["evidence"] = ok
        why = m.get("why") if isinstance(m.get("why"), dict) else None
        if why and why.get("confidence") in ("FACT", "HIGH") and not m.get("evidence"):
            dropped.append(f"{key}: a {why['confidence']} cause whose evidence links code could not read is MEDIUM")
            m["why"] = why = {**why, "confidence": "MEDIUM"}
        if why and why.get("confidence") in CONFIDENCE_ORDER:
            rank = CONFIDENCE_ORDER.index(why["confidence"])
            kept = [{**p, "confidence": CONFIDENCE_ORDER[max(rank, CONFIDENCE_ORDER.index(p["confidence"]))]}
                    if p.get("confidence") in CONFIDENCE_ORDER else p for p in kept]
        out[key] = {**{k: v for k, v in m.items() if v}, **({"prs": kept} if kept else {})}
    return out, list(dict.fromkeys(dropped))


def _strs(value) -> list[str]:
    return [x for x in value if isinstance(x, str)] if isinstance(value, list) else []


def analysis_notes(record: dict | None, day: date, token: str) -> dict:
    """What the report shows of the analysis step's record (``analyze()``): the agent's notes by
    change, checked again here (``validate_analysis()``: the record crossed from the agent's
    runner) and with their PRs and PR links read (``check_prs()``), each with the ``fp`` of the
    change it was written on; its summary; the changes it was asked about and those past the
    limit; what code left out; and the error that kept the analysis out of the report, published
    in its place (R6). A record of any other shape is that error, never a crash."""
    if not isinstance(record, dict):
        return {"error": "the analysis step left no record"}
    if record.get("day") != day.isoformat():
        return {"error": f"the analysis record is of {_text(record.get('day'), 40)}, not of {day}"}
    fps = record.get("fps") if isinstance(record.get("fps"), dict) else {}
    fps = {k: v for k, v in fps.items() if isinstance(v, str)}
    out = {"error": _text(record.get("error"), 1000), "summary": "", "notes": {}, "dropped": [],
           "asked": list(fps), "skipped": _strs(record.get("skipped"))}
    if out["error"] or not record.get("raw"):
        return out
    checked, dropped = validate_analysis(record["raw"], set(fps))
    if checked is None:
        out["error"] = "; ".join(dropped)
        return out
    reader = _PRReader(token)
    notes, unread = check_prs(checked["events"], token, reader)
    summary = _safe_text(checked["summary"], reader, unread)
    out.update(summary=summary, notes={k: {**n, "fp": fps[k]} for k, n in notes.items()},
               dropped=[_text(d, 300) for d in _strs(record.get("dropped"))][:20] + dropped + list(dict.fromkeys(unread)))
    return out


def analyze(store, day: date, *, as_of: bool = False) -> dict:
    """The analysis step, on a self-hosted runner with a read-only token: the day's changes as the
    report will see them (``gather()``, ``events()``), the agent's notes on the first
    ``ANALYSIS_EVENTS_MAX``, checked (``validate_analysis()``), as a record for the report step:
    the notes by change key, each change's ``fp``, the changes not asked about, what was left out,
    and the error when the agent did not work. Writes nothing; no change, no agent."""
    record: dict = {"day": day.isoformat(), "at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}"}
    try:
        g = gather(store, day, as_of=as_of)
        evs = events(g["found"], g["vs"], g["vs_before"], _order(g["data"]["models"]))
        asked, skipped = evs[:ANALYSIS_EVENTS_MAX], evs[ANALYSIS_EVENTS_MAX:]
        record.update(since=g["baseline"]["date"], fps={e["event"]: e["fp"] for e in asked},
                      skipped=[e["event"] for e in skipped])
        if skipped:
            log.warning("%d of %d changes are not analysed (ANALYSIS_EVENTS_MAX %d)", len(skipped), len(evs),
                        ANALYSIS_EVENTS_MAX)
        if not asked:
            return record
        facts = render_report(day, g["data"], g["baseline"], g["found"], g["vs"], g["vs_before"], [], {}, {})
        context = {"events.md": events_context(asked, g["data"], g["baseline"], day), "report.md": facts}
        raw = run_analysis_agent(context, day.isoformat(), g["baseline"]["date"], history_since(asked, day))
        if raw is None:
            raise RuntimeError("the analysis agent gave no inferencex-analysis block")
        raw = _redact(raw)  # before the record: it is a public artifact
        checked, dropped = validate_analysis(raw, {e["id"] for e in asked})
        if checked is None:
            raise RuntimeError("; ".join(dropped))
        key = {e["id"]: e["event"] for e in asked}
        record["raw"] = {"summary": raw.get("summary"),
                         "events": {key[i]: n for i, n in raw["events"].items() if i in key}}
        record["dropped"] = [d for d in dropped if d.split(":", 1)[0] not in key]  # the rest is checked again
        log.info("analysis: notes on %d of %d changes", len(checked["events"]), len(asked))
    except Exception as e:  # the report goes out with the facts and says the agent did not work
        log.error("analysis: %s", redact_secrets(traceback.format_exc()))
        record["error"] = redact_secrets(_why(e))[:1000]
    return record


# ---------------------------------------------------------------------------
# Publishing
# ---------------------------------------------------------------------------

def find_report_issue(token: str, repo: str, day: date) -> int | None:
    """The day's report issue, open or closed (under its title before the rename too): newest
    first, down to the issues opened before the day (its issue was opened on it or, by a report
    of a past day, later)."""
    titles = {t.format(day=day.isoformat()) for t in (TITLE, *OLD_TITLES)}
    for page in range(1, 100):
        resp = gh_get(f"https://api.github.com/repos/{repo}/issues", headers=gh_headers(token),
                      params={"state": "all", "labels": LABEL, "per_page": 100, "page": page,
                              "sort": "created", "direction": "desc"})
        resp.raise_for_status()
        issues = resp.json()
        for issue in issues:
            if issue.get("title") in titles:
                return issue["number"]
        if len(issues) < 100 or (issues[-1].get("created_at") or "")[:10] < day.isoformat():
            break
    return None


def publish_issue(token: str, repo: str, day: date, body: str) -> int:
    """Write the report into the day's issue: a re-run edits the one it opened. A new issue is
    opened with a short body first: GitHub refuses a new issue's long body (422), but takes it in
    an edit (as ``ledger_render.publish_shadow()``)."""
    number = find_report_issue(token, repo, day)
    if number is None:
        number = create_github_issue(token, TITLE.format(day=day.isoformat()), "The report follows.",
                                     labels=[LABEL], repo=repo)["number"]
    update_issue_body(token, repo, number, body)
    return number


def _fits(body: str) -> bool:
    return len(body.encode("utf-8")) <= GITHUB_ISSUE_BODY_MAX_BYTES


def _fit(body: str) -> str:
    """*body* without the every-curve table when it would not fit an issue."""
    if _fits(body):
        return body
    start = body.rfind("<details><summary>Every tracked curve")  # code's own, after all agent text
    end = body.find("</details>", start) if start >= 0 else -1
    if end < 0:
        return body
    return body[:start] + "(The table of every curve did not fit.)\n" + body[end + len("</details>"):]


def gather(store, day: date, as_of: bool = False) -> dict:
    """What a report of *day* compares: InferenceX's curves (as of the end of *day* with *as_of*),
    the state and its version, the baseline (the newest snapshot from before the day, else
    InferenceX as of the day before), the changes and both days' MI355X comparisons. The analysis
    step and the report step read the same. A day a later report has followed (its snapshot is
    in the state) is read as of the day whatever *as_of* says: a re-run of it, live, would report
    again what the later report did."""
    state, version = read_state(store)
    if not as_of and any(s.get("date", "") > day.isoformat() for s in state.get("snapshots") or []):
        log.info("the report of a later day is out: InferenceX is read as of %s", day)
        as_of = True
    data = read_inferencex(day, as_of=as_of)
    tracked = {m["name"] for m in data["models"]}
    baseline = baseline_of(state, day)
    if baseline is None:
        baseline = inferencex_as_of(data["models"], day - timedelta(days=1), data["labels"]["vendor"])
        baseline["first"] = not state.get("snapshots")
    # A model InferenceX did not answer for keeps the baseline's curves, for tomorrow too.
    for k, c in baseline["curves"].items():
        if c["model"] in data["unread"]:
            data["curves"].setdefault(k, c)
    data["changelog"] = read_changelog(baseline["date"], day.isoformat())
    found = changes(baseline["curves"], data["curves"], tracked)
    # A curve of a workload InferenceX deprecated for the model is gone from build_curves(), not
    # from InferenceX: the report says so and does not rank it as a lost MI355X curve.
    deprecated = {(m["name"], s) for m in data["models"] for s in m.get("deprecatedScenarios") or []}
    for ch in found:
        if ch["kind"] == "gone" and (ch["curve"]["model"], ch["curve"]["scenario"]) in deprecated:
            ch["deprecated"] = True
    return {"data": data, "state": state, "version": version, "baseline": baseline, "found": found,
            "vs": versus(data["curves"]), "vs_before": versus(baseline["curves"]), "as_of": as_of}


def compare_part(store, day: date, data: dict, baseline: dict, *, out_dir: Path | None, screenshots: bool,
                 write: bool, as_of: bool) -> dict:
    """The every-engine comparison of the day (``perf_compare.compare_report()``), against the
    baseline's records (``compare_baseline()``), with its page and screenshots: the page
    goes to the branch as ``compare/<hash>.html`` (a hash of its content, so it never changes
    once written; linked as GitHub's page of it, ``blob_url()``) and to *out_dir* as
    ``compare.html``; each model's chart is ``compare/<hash>.png`` (``perf_compare.plan_shots()``),
    taken only when the branch does not have it, and, like InferenceX's charts, not for a past
    day or when nothing would keep it. Also InferenceX's news (``read_news()``, ``pick_news()``).
    Returns what ``render_compare()`` shows, the ``record`` for the snapshot, and the screenshots
    ``tried`` and their ``errors``."""
    import tempfile
    before = compare_baseline(data["models"], baseline, data["labels"]["vendor"])
    # The comparison lists the models in InferenceX's own order, as the hand-made one did.
    names = sorted((m["name"] for m in data["models"]), key=data["listed"].index)
    rep = perf_compare.compare_report(names, data["lines"], before, day, data["labels"])
    # SGLang's position is in the AMD team's order of priority instead, TRACKED_FAMILIES'.
    priority = [m["name"] for m in data["models"]]
    rep["position"].sort(key=lambda r: priority.index(r["model"]))
    template = perf_compare.TEMPLATE.read_text(encoding="utf-8")
    html = perf_compare.render_page(rep["page"], template).encode("utf-8")
    page_path = f"compare/{hashlib.sha256(html).hexdigest()[:16]}.html"
    page_url, page_file = None, None
    if write:
        if not store.has(page_path):
            store.put_bytes(page_path, html, f"perf report {day}: every-engine comparison page")
        page_url = store.blob_url(page_path)
    if out_dir:
        page_file = out_dir / "compare.html"
        page_file.parent.mkdir(parents=True, exist_ok=True)
        page_file.write_bytes(html)
        page_url = page_url or page_file.resolve().as_uri()

    plans = perf_compare.plan_shots(rep["page"], template)
    urls, images, todo = {}, {}, []
    for plan in plans:
        if store.has(plan["path"]):
            urls[plan["path"]] = store.url(plan["path"])
        else:
            todo.append(plan)
    tried = todo if todo and screenshots and (write or out_dir) and not as_of else []
    if as_of:
        images = {plan["path"]: {"error": f"no screenshot is taken for a report of a past day ({day})"} for plan in todo}
    if tried:
        log.info("taking %d of %d comparison screenshots", len(tried), len(plans))
        try:
            with tempfile.TemporaryDirectory() as tmp:
                if page_file is None:
                    page_file = Path(tmp) / "compare.html"
                    page_file.write_bytes(html)
                images = take_compare_shots(page_file, tried)
        except Exception as e:  # no browser: the report goes out without the new charts
            log.exception("comparison screenshots")
            images = {plan["path"]: {"error": _why(e)} for plan in tried}
    for plan in todo:
        img = images.get(plan["path"]) or {}
        if "png" not in img:
            log.warning("comparison screenshot of %s: %s", plan["model"], img.get("error", "not taken"))
            continue
        if out_dir:
            f = out_dir / plan["path"]
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(img["png"])
            urls[plan["path"]] = f.resolve().as_uri()
        if write:
            store.put_bytes(plan["path"], img["png"], f"perf report {day}: {plan['model']} every-engine chart")
            urls[plan["path"]] = store.url(plan["path"])
    shots = [{**plan, "url": urls.get(plan["path"]),
              "error": (images.get(plan["path"]) or {}).get("error") or ("" if plan["path"] in urls else "not taken")}
             for plan in plans]
    entries = read_news()
    return {"report": rep, "record": rep["record"], "page_url": page_url, "shots": shots,
            "news": pick_news(entries, day) if entries is not None else None,
            "tried": [plan["path"] for plan in tried],
            "errors": {plan["path"]: (images.get(plan["path"]) or {}).get("error", "not taken")
                       for plan in tried if plan["path"] not in urls}}


def run(store, day: date, *, publish=None, out_dir: Path | None = None, screenshots: bool = True,
        write: bool = True, as_of: bool = False, analysis: dict | None = None) -> dict:
    """One report. *publish(body) -> issue number* posts it (None: not posted); *write* saves the
    images, the comparison page and the snapshot to *store*. *as_of* (a past day) reads InferenceX
    as it was at the end of *day* and takes no screenshot: InferenceX's chart shows its curves now.
    *analysis* (``analysis_notes()``) is the agent's part, None when no agent was asked. Returns the
    body, the issue, the screenshots tried and those of them that failed (of InferenceX's charts,
    and ``compare_…`` of the comparison's), and the analysis's error."""
    g = gather(store, day, as_of=as_of)
    data, state, version, baseline, as_of = g["data"], g["state"], g["version"], g["baseline"], g["as_of"]
    found, vs, vs_before = g["found"], g["vs"], g["vs_before"]

    charts = plan_charts(data["models"], data["curves"])
    urls, images = {}, {}
    todo = []
    for ch in charts:
        if store.has(ch["path"]):
            urls[ch["path"]] = store.url(ch["path"])
        else:
            todo.append(ch)
    # A screenshot nothing keeps (a dry run without --out), or of a past day, is not taken.
    tried = todo if todo and screenshots and (write or out_dir) and not as_of else []
    if as_of:
        images = {ch["path"]: {"error": f"InferenceX's chart shows its curves now, not as of {day}"} for ch in todo}
    if tried:
        log.info("taking %d of %d screenshots", len(tried), len(charts))
        try:
            images = take_screenshots(tried, data["labels"])
        except Exception as e:  # no browser: the report goes out without the new charts
            log.exception("screenshots")
            images = {ch["path"]: {"error": _why(e)} for ch in tried}
    for ch in todo:
        img = images.get(ch["path"]) or {}
        if "png" not in img:
            log.warning("screenshot %s: %s", ch["url"], img.get("error", "not taken"))
            continue
        if out_dir:
            f = out_dir / ch["path"]
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(img["png"])
            urls[ch["path"]] = f.resolve().as_uri()
        if write:
            store.put_bytes(ch["path"], img["png"], f"perf report {day}: {ch['model']} chart")
            urls[ch["path"]] = store.url(ch["path"])

    compare = compare_part(store, day, data, baseline, out_dir=out_dir, screenshots=screenshots, write=write,
                           as_of=as_of)
    body = _fit(render_report(day, data, baseline, found, vs, vs_before, charts, images, urls, analysis, compare))
    if not _fits(body) and analysis and (analysis.get("notes") or analysis.get("summary")):
        # The agent's notes must not keep the facts out of the issue (R6): they go, and say so.
        analysis = {**analysis, "notes": {}, "summary": "",
                    "error": f"its notes made the report longer than an issue takes ({GITHUB_ISSUE_BODY_MAX_BYTES:,} bytes)"}
        body = _fit(render_report(day, data, baseline, found, vs, vs_before, charts, images, urls, analysis, compare))
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "report.md").write_text(body, encoding="utf-8")
    issue = publish(body) if publish else None
    newer = [s["date"] for s in state.get("snapshots") or [] if s.get("date", "") > day.isoformat()]
    if write and newer:
        # A later report compared with the snapshot it found; replacing this day's would change
        # what that report's re-run compares with.
        log.warning("state.json kept: it holds the snapshot of %s", max(newer))
    elif write:
        snapshot = {"date": day.isoformat(), "baseline": baseline["date"], "issue": issue,
                    "curves": data["curves"], "unread": data["unread"], "compare": compare["record"]}
        store.put(STATE_FILE, with_snapshot(state, snapshot), version, f"perf report {day}")
    errors = {ch["path"]: (images.get(ch["path"]) or {}).get("error", "not taken")
              for ch in tried if ch["path"] not in urls}
    # On a day with no change the agent had nothing to do: its failure is not the report's.
    return {"body": body, "issue": issue, "errors": errors, "charts": len(charts), "tried": len(tried),
            "compare_errors": compare["errors"], "compare_tried": len(compare["tried"]),
            "analysis_error": ((analysis or {}).get("error") or "") if found else ""}


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--date", help="the report's UTC day, YYYY-MM-DD (default: today). A past day reads "
                                   "InferenceX as of that day and takes no screenshot")
    where = ap.add_mutually_exclusive_group()
    where.add_argument("--dry-run", action="store_true",
                       help="read the perf-report branch but write nothing: print the report, keep the images in --out")
    where.add_argument("--local", help="keep state.json and the images in this directory; post nothing")
    ap.add_argument("--out", help="also write report.md and the new screenshots here")
    ap.add_argument("--no-screenshots", action="store_true", help="take no screenshots")
    ap.add_argument("--live", action="store_true",
                    help="with --date of yesterday: read InferenceX now and take the screenshots, for a run whose "
                         "day was fixed before 00:00 UTC (the workflow's day job); an older day is still read as of it")
    agent = ap.add_mutually_exclusive_group()
    agent.add_argument("--analyze", metavar="FILE",
                       help="the analysis step only: run the analysis agent on the day's changes and write its "
                            "notes to FILE; writes nothing else (state from --local or the perf-report branch)")
    agent.add_argument("--analysis", metavar="FILE",
                       help="show the analysis step's notes from FILE; a missing FILE or a failed agent is "
                            "published as the agent's failure, and the job fails after posting")
    args = ap.parse_args()
    today = datetime.now(timezone.utc).date()
    try:
        day = date.fromisoformat(args.date) if args.date else today
    except ValueError:
        print(f"ERROR: --date {args.date!r} is not a day (YYYY-MM-DD)", file=sys.stderr)
        return 1
    if day > today:
        print(f"ERROR: --date {day} is after today ({today}, UTC)", file=sys.stderr)
        return 1
    # A past day is read as InferenceX had it then, unless the run fixed its day before midnight.
    as_of = day < today and not (args.live and day >= today - timedelta(days=1))
    repo = os.environ.get("BOT_REPO", "bingxche/sglang-ci-bot")
    token = os.environ.get("PERF_REPORT_TOKEN") or os.environ.get("GH_PAT") or os.environ.get("GITHUB_TOKEN") or ""
    out_dir = Path(args.out) if args.out else None
    if not args.local and not token:
        print("ERROR: PERF_REPORT_TOKEN (or GH_PAT) must be set", file=sys.stderr)
        return 1
    if args.analyze:
        store = LocalReportStore(args.local) if args.local else GitHubReportStore(token, repo)
        record = analyze(store, day, as_of=as_of)
        Path(args.analyze).write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8", errors="replace")
        if record.get("error"):
            print(f"ERROR: the analysis agent did not work: {record['error']}", file=sys.stderr)
            return 1
        log.info("analysis of %d changes in %s", len(record.get("fps") or {}), args.analyze)
        return 0
    analysis = None
    if args.analysis:
        # The record crossed from the agent's runner: anything wrong with it is the agent's
        # failure, published as such, never a report that does not go out.
        try:
            f = Path(args.analysis)
            if f.stat().st_size > ANALYSIS_RECORD_MAX_BYTES:
                raise ValueError(f"{f.stat().st_size:,} bytes, over {ANALYSIS_RECORD_MAX_BYTES:,}")
            record = json.loads(f.read_text(encoding="utf-8"))
        except Exception as e:  # a missing file, not JSON, too deep (RecursionError), ...
            log.warning("no analysis record: %s: %s", type(e).__name__, str(e)[:200])
            record = None
        try:
            analysis = analysis_notes(record, day, token)
        except Exception as e:
            log.error("analysis record: %s", redact_secrets(traceback.format_exc()))
            analysis = {"error": f"its record could not be read ({type(e).__name__})"}
        for why in analysis.get("dropped") or []:
            log.warning("left out of the analysis: %s", why)
    if args.local:
        store, publish, write = LocalReportStore(args.local), None, True
    else:
        store = GitHubReportStore(token, repo)
        write = not args.dry_run
        publish = None if args.dry_run else (lambda body: publish_issue(token, repo, day, body))
        if write:
            store.ensure_branch(readme=BRANCH_README)
    result = run(store, day, publish=publish, out_dir=out_dir, screenshots=not args.no_screenshots, write=write,
                 as_of=as_of, analysis=analysis)
    if publish is None:
        sys.stdout.write(result["body"])
    else:
        log.info("report in issue #%s", result["issue"])
    for path, why in {**result["errors"], **result["compare_errors"]}.items():
        print(f"::warning::screenshot {path} failed: {why}")
    rc = 0
    # Every screenshot tried of InferenceX's charts failed (its page changed under the script, or no
    # browser), or every one of the comparison page's: the one's success does not hide the other.
    if any(result[f"{of}tried"] and len(result[f"{of}errors"]) == result[f"{of}tried"] for of in ("", "compare_")):
        print("ERROR: every screenshot failed", file=sys.stderr)
        rc = 1
    # The agent did not work: the report says so and went out with the facts; the job fails (R6).
    if result.get("analysis_error"):
        print(f"ERROR: the analysis agent did not work: {result['analysis_error']}", file=sys.stderr)
        rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
