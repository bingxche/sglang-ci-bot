#!/usr/bin/env python3
"""Daily InferenceX perf report: how SemiAnalysis's published curves for MI355X and for B200 and
B300, with SGLang and with vLLM, changed since the last report, for InferenceX's current models of
the families the AMD team tracks, with InferenceX's own comparison chart of each.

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
6. writes the images and ``state.json`` to this repo's ``perf-report`` branch, and the report to
   the day's ``[Perf Report]`` issue (``publish_issue()``).

Code only: no agent reads or writes anything here.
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
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import requests

from ledger import GitHubStore, LocalStore
from utils import (
    GH_RETRY_DELAYS,
    GH_RETRY_ERRORS,
    GH_RETRY_STATUSES,
    GH_TIMEOUT,
    GITHUB_ISSUE_BODY_MAX_BYTES,
    create_github_issue,
    gh_get,
    gh_headers,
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
TITLE = "[Perf Report] InferenceX MI355X vs B200/B300 - {day}"

# A curve change of at least this much (throughput at equal interactivity) is marked.
SIGNIFICANT_PCT = 3.0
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
    """Display names: GPUs, frameworks, workloads and precisions by InferenceX key."""
    precisions = {*PRECISION_LABELS, *(p for p in options.get("precisions") or [] if isinstance(p, str))}
    return {
        "gpu": {h["key"]: h.get("label") or h["key"] for h in options.get("hardware") or []},
        "framework": {f["key"]: f.get("label") or f["key"] for f in options.get("frameworks") or []},
        "scenario": {s["key"]: s.get("label") or s["key"] for s in options.get("scenarios") or []},
        "precision": {p: PRECISION_LABELS.get(p, p.upper()) for p in precisions},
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
    of the end of *day* with *as_of*), the models it did not answer for, and the display names."""
    options = infx_get("views/options")
    models = tracked_models(options)
    if not models:
        raise InferenceXError("no current model of the tracked families in /views/options")
    curves, unread = {}, []
    for m in models:
        try:
            rows = benchmark_rows(m, day if as_of else None)
        except InferenceXError as e:
            log.warning("skipping %s: %s", m["name"], e)
            unread.append(m["name"])
            continue
        curves.update(build_curves(m, rows))
    if len(unread) == len(models):
        raise InferenceXError("InferenceX answered for none of the tracked models")
    return {"models": models, "curves": curves, "unread": unread, "labels": labels_of(options)}


def inferencex_as_of(models: list[dict], day: date) -> dict:
    """The tracked curves as InferenceX had them at the end of *day*: the first report's baseline."""
    curves = {}
    for m in models:
        try:
            rows = benchmark_rows(m, day)
        except InferenceXError as e:
            log.warning("no baseline for %s: %s", m["name"], e)
            continue
        curves.update(build_curves(m, rows))
    return {"date": day.isoformat(), "curves": curves, "source": "inferencex"}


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
    """InferenceX's runs from *since* to *until* (dates), by GitHub run id: name and link. Empty
    when InferenceX does not answer: the report then links the runs without their names."""
    try:
        data = infx_get("workflow-changelogs", {"from": since, "to": until})
    except InferenceXError as e:
        log.warning("no changelog: %s", e)
        return {}
    runs = {}
    for d in (data or {}).get("dates") or []:
        for r in d.get("runs") or []:
            if r.get("github_run_id"):
                runs[str(r["github_run_id"])] = {"name": english(r.get("name") or ""), "url": r.get("html_url")}
    return runs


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
    pct = (r - 1) * 100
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


def render_report(day: date, data: dict, baseline: dict, found: list[dict], vs: dict, vs_before: dict,
                  charts: list[dict], images: dict[str, dict], urls: dict[str, str]) -> str:
    """The issue body."""
    labels, models = data["labels"], data["models"]
    key = _order(models)
    multi = {m["name"] for m in models if len(m.get("dbKeys") or []) > 1}
    since = baseline["date"]
    baseline_note = (f"the report of {since}" if baseline.get("source") != "inferencex"
                     else f"InferenceX as of {since} (first report)" if baseline.get("first")
                     else f"InferenceX as of {since} (no saved report before {day})")
    lines = [
        f"# InferenceX perf report — {day.isoformat()}",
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
              "<sub>Written by `scripts/perf_report.py` from InferenceX's public API, by code only. "
              "Data: SemiAnalysis InferenceX.</sub>"]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Publishing
# ---------------------------------------------------------------------------

def find_report_issue(token: str, repo: str, day: date) -> int | None:
    """The day's report issue, open or closed: newest first, down to the issues opened before the
    day (its issue was opened on it or, by a report of a past day, later)."""
    title = TITLE.format(day=day.isoformat())
    for page in range(1, 100):
        resp = gh_get(f"https://api.github.com/repos/{repo}/issues", headers=gh_headers(token),
                      params={"state": "all", "labels": LABEL, "per_page": 100, "page": page,
                              "sort": "created", "direction": "desc"})
        resp.raise_for_status()
        issues = resp.json()
        for issue in issues:
            if issue.get("title") == title:
                return issue["number"]
        if len(issues) < 100 or (issues[-1].get("created_at") or "")[:10] < day.isoformat():
            break
    return None


def publish_issue(token: str, repo: str, day: date, body: str) -> int:
    """Write the report into the day's issue: a re-run edits the one it opened."""
    number = find_report_issue(token, repo, day)
    if number is None:
        return create_github_issue(token, TITLE.format(day=day.isoformat()), body, labels=[LABEL], repo=repo)["number"]
    update_issue_body(token, repo, number, body)
    return number


def _fit(body: str) -> str:
    """*body* without the every-curve table when it would not fit an issue."""
    if len(body.encode("utf-8")) <= GITHUB_ISSUE_BODY_MAX_BYTES:
        return body
    start, end = body.find("<details><summary>Every tracked curve"), body.find("</details>")
    return body[:start] + "(The table of every curve did not fit.)\n" + body[end + len("</details>"):]


def run(store, day: date, *, publish=None, out_dir: Path | None = None, screenshots: bool = True,
        write: bool = True, as_of: bool = False) -> dict:
    """One report. *publish(body) -> issue number* posts it (None: not posted); *write* saves the
    images and the snapshot to *store*. *as_of* (a past day) reads InferenceX as it was at the end
    of *day* and takes no screenshot: InferenceX's chart shows its curves now. Returns the body,
    the issue, the screenshots tried and those of them that failed."""
    data = read_inferencex(day, as_of=as_of)
    tracked = {m["name"] for m in data["models"]}
    state, version = read_state(store)
    baseline = baseline_of(state, day)
    if baseline is None:
        baseline = inferencex_as_of(data["models"], day - timedelta(days=1))
        baseline["first"] = not state.get("snapshots")
    # A model InferenceX did not answer for keeps the baseline's curves, for tomorrow too.
    for k, c in baseline["curves"].items():
        if c["model"] in data["unread"]:
            data["curves"].setdefault(k, c)
    data["changelog"] = read_changelog(baseline["date"], day.isoformat())
    found = changes(baseline["curves"], data["curves"], tracked)
    vs, vs_before = versus(data["curves"]), versus(baseline["curves"])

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

    body = _fit(render_report(day, data, baseline, found, vs, vs_before, charts, images, urls))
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
                    "curves": data["curves"], "unread": data["unread"]}
        store.put(STATE_FILE, with_snapshot(state, snapshot), version, f"perf report {day}")
    errors = {ch["path"]: (images.get(ch["path"]) or {}).get("error", "not taken")
              for ch in tried if ch["path"] not in urls}
    return {"body": body, "issue": issue, "errors": errors, "charts": len(charts), "tried": len(tried)}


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
    args = ap.parse_args()
    today = datetime.now(timezone.utc).date()
    day = date.fromisoformat(args.date) if args.date else today
    if day > today:
        print(f"ERROR: --date {day} is after today ({today}, UTC)", file=sys.stderr)
        return 1
    repo = os.environ.get("BOT_REPO", "bingxche/sglang-ci-bot")
    token = os.environ.get("PERF_REPORT_TOKEN") or os.environ.get("GH_PAT") or os.environ.get("GITHUB_TOKEN") or ""
    out_dir = Path(args.out) if args.out else None
    if args.local:
        store, publish, write = LocalReportStore(args.local), None, True
    else:
        if not token:
            print("ERROR: PERF_REPORT_TOKEN (or GH_PAT) must be set", file=sys.stderr)
            return 1
        store = GitHubReportStore(token, repo)
        write = not args.dry_run
        publish = None if args.dry_run else (lambda body: publish_issue(token, repo, day, body))
        if write:
            store.ensure_branch(readme=BRANCH_README)
    result = run(store, day, publish=publish, out_dir=out_dir, screenshots=not args.no_screenshots, write=write,
                 as_of=day < today)
    if publish is None:
        sys.stdout.write(result["body"])
    else:
        log.info("report in issue #%s", result["issue"])
    for path, why in result["errors"].items():
        print(f"::warning::screenshot {path} failed: {why}")
    # Every screenshot tried failed: InferenceX's page changed under the script, or no browser.
    if result["tried"] and len(result["errors"]) == result["tried"]:
        print("ERROR: every screenshot failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
