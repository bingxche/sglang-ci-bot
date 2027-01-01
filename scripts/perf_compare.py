"""The InferenceX Daily Report's every-engine comparison: MI355X against every other chip, each
with its fastest engine, and one chart of every engine on AMD chips.

InferenceX draws each engine family (SGLang, vLLM, …) on a separate chart, and the report's own
MI355X vs B200 / B300 table compares one framework with itself. A chip's standing is what its
fastest engine reaches, so this part compares chips, each at its best: on the agentic workload,
every chip, framework, deployment (single-node, multi-node, disaggregated) and precision of a
model InferenceX publishes, previews included. It follows the hand-made daily comparison the AMD
team started from (rules in each function).

``perf_report.py`` reads InferenceX and builds the lines (``compare_lines()`` there); this module
only computes on them and renders: the table (``compare_model()``, ``table_cells()``), what
changed since the last report (``compare_record()``, ``since_last_time()``), the self-contained interactive
page (``page_data()``, ``render_page()``, template ``perf_compare.html``) and the screenshot of
it each model gets (``plan_shots()``).

A line is one chip x framework x speculative-decoding method x precision (``line_key()``), with
its single-node, multi-node, disaggregated and offloaded points together, reduced to its Pareto
front: ``{"chip", "engine", "spec", "precision", "date", "ids", "deploy", "front": [[x, y], …]}``,
x the P90 interactivity (tok/s/user) and y the token throughput per chip, by increasing x.
"""

import hashlib
import json
import math
import re
from datetime import date
from pathlib import Path
from urllib.parse import quote

COMPARE_SCENARIO = "agentic-traces"
AMD_CHIP = "mi355x"
AMD_VENDOR = "AMD"
# The P90 interactivity each model is compared at (tok/s/user): a hand-picked setting, one per
# model, as the AMD team's daily comparison picked it (where most engines have measured points).
# A model not in it gets compare_at()'s choice.
COMPARE_AT = {
    "Ergo": 150, "DeepSeek-V4.1-Flash": 200, "Kimi-K3.1-Pro": 100, "GLM-5.2": 150, "GLM-5.3-Flash": 200,
    "MiniMax-M3.1-Flash": 150, "Muse-Spark-Open": 200, "Qwen3.8-Flash-Next": 100,
}
COMPARE_AT_FALLBACK = (200, 150, 100, 75, 50, 30)
COMPARE_AT_DEFAULT = 100
# The table's chip columns (InferenceX key, column name), then "vs. another chip": every chip of a
# vendor not in MAJOR_VENDORS.
COLUMN_CHIPS = (("b200", "B200"), ("b300", "B300"), ("gb200", "GB200"), ("gb300", "GB300"), ("vr200", "VR200"),
                ("tpuv7", "TPU7x"))
MAJOR_VENDORS = ("AMD", "NVIDIA", "Google")
SHORT_CHIP_NAMES = {"sn50": "SN50", "trn3": "Trn3", "jalapeno": "Jalapeño"}
# Engine families, first match in a framework's key wins (``dynamo-sglang`` is SGLang).
ENGINE_FAMILIES = (("vllm", "vLLM"), ("sglang", "SGLang"), ("trt", "TRTLLM"), ("atom", "ATOM"),
                   ("tokenspeed", "TokenSpeed"))
SGLANG = "sglang"
# SGLang on an AMD chip against SGLang and vLLM on the NVIDIA chips of its generation.
SAME_GENERATION = (("mi355x", "MI355X", (("b300", "B300"), ("gb300", "GB300"))),
                   ("mi455x", "MI455X", (("vr200", "VR200"),)))
RIVAL_ENGINES = (("sglang", "SGLang"), ("vllm", "vLLM"))
OTHER_ENGINES = "other"
# Models whose engines use different speculative drafters, which InferenceX calls not comparable.
DIFFERENT_DRAFTERS = ("Kimi-K3.1-Pro",)
# Interactivity values two engines are compared at, log-spaced over the range both were measured in.
POSITION_SAMPLES = 64
GAPS_SHOWN = 3
# What InferenceX marks as a preview that may still change: these chips, and engines whose key ends so.
PREVIEW_CHIPS = ("vr200", "tpuv7", "trn3", "jalapeno", "ascend950pr")
PREVIEW_ENGINE_SUFFIX = "gpt-ada"
# A newest MI355X SGLang result older than this many days is flagged.
STALE_DAYS = 14
# A change of a chip's or engine's value at the compared interactivity smaller than this is not shown.
CHANGE_MIN_PCT = 2.0
# The page's default other chips, drawn as their best-engine envelope.
DEFAULT_RIVALS = ("b200", "b300")
# The other chips of a screenshot, every SGLang and vLLM line of theirs: MI355X's generation.
SHOT_RIVALS = ("b300", "gb300")
# Interactivity values an envelope is sampled at, log-spaced, besides each line's own points.
ENVELOPE_SAMPLES = 32
SHOT_VIEWPORT = {"width": 1100, "height": 760}
TEMPLATE = Path(__file__).with_name("perf_compare.html")
_FOOTNOTES_RE = re.compile("[\u00b9\u00b2\u00b3\u2070-\u209f\u2122\u00ae]")


# ---------------------------------------------------------------------------
# Lines and values
# ---------------------------------------------------------------------------

def line_key(chip: str, engine: str, spec: str, precision: str) -> str:
    return "|".join((chip, engine, spec or "none", precision or ""))


def value_at(front: list, x: float) -> tuple[float, bool] | None:
    """A line's throughput at interactivity *x* and whether it is a lower bound: between two of
    its Pareto points linear in log-log (as InferenceX's log axes draw it); below its lowest
    interactivity its first point's throughput, a lower bound (the line was only measured at a
    higher interactivity, where throughput is lower); None above its highest."""
    if not front or x > front[-1][0]:
        return None
    if x <= front[0][0]:
        return front[0][1], x < front[0][0]
    for (x0, y0), (x1, y1) in zip(front, front[1:]):
        if x <= x1:
            if x1 == x0 or x == x1:
                return y1, False
            t = (math.log(x) - math.log(x0)) / (math.log(x1) - math.log(x0))
            return math.exp(math.log(y0) + (math.log(y1) - math.log(y0)) * t), False
    return None


def family(engine: str) -> str:
    """The engine family of a framework key: the first of ``ENGINE_FAMILIES`` its key contains,
    else the key itself."""
    return next((k for k, _ in ENGINE_FAMILIES if k in engine), engine)


def strip_footnotes(label: str) -> str:
    """InferenceX's label without its footnote marks (``ATOM¹`` -> ``ATOM``)."""
    return " ".join(_FOOTNOTES_RE.sub("", label or "").split())


def family_label(fam: str, labels: dict) -> str:
    """A family's display name: ``ENGINE_FAMILIES``'s, else InferenceX's framework label."""
    return dict(ENGINE_FAMILIES).get(fam) or strip_footnotes(labels.get("framework", {}).get(fam) or fam)


def chip_label(chip: str, labels: dict) -> str:
    return strip_footnotes(labels.get("gpu", {}).get(chip) or chip.upper())


def is_amd(chip: str, vendors: dict) -> bool:
    return chip == AMD_CHIP or vendors.get(chip) == AMD_VENDOR


def is_preview(line: dict) -> bool:
    return line["engine"].endswith(PREVIEW_ENGINE_SUFFIX) or line["chip"] in PREVIEW_CHIPS


def chip_value(lines: dict[str, dict], chip: str, x: float, fam: str | None = None) -> dict | None:
    """A chip's throughput at *x*: the highest ``value_at()`` of its lines (every engine,
    precision and method; of family *fam* only when given), a lower bound competing on its raw
    value, with the winning line's ``key`` and ``bound`` flag. Never one merged frontier: each
    line is read on its own. None when no line reaches *x*."""
    best = None
    for key, line in sorted(lines.items()):
        if line["chip"] != chip or (fam is not None and family(line["engine"]) != fam):
            continue
        v = value_at(line["front"], x)
        if v is not None and (best is None or v[0] > best["value"]):
            best = {"value": v[0], "bound": v[1], "key": key}
    return best


def compare_at(model: str, lines: dict[str, dict], saved: int | None = None) -> int:
    """The interactivity *model* is compared at: ``COMPARE_AT``'s, else the one the last report
    used (*saved*), else the highest of ``COMPARE_AT_FALLBACK`` at which MI355X has a measured
    value (not a bound), else ``COMPARE_AT_DEFAULT``."""
    if model in COMPARE_AT:
        return COMPARE_AT[model]
    if saved:
        return saved
    for x in COMPARE_AT_FALLBACK:
        v = chip_value(lines, AMD_CHIP, x)
        if v and not v["bound"]:
            return x
    return COMPARE_AT_DEFAULT


def has_amd_result(lines: dict[str, dict]) -> bool:
    return any(line["chip"] == AMD_CHIP for line in lines.values())


# ---------------------------------------------------------------------------
# The table
# ---------------------------------------------------------------------------

def compare_model(lines: dict[str, dict], x: float, labels: dict) -> dict:
    """One model's numbers at *x*: MI355X's ``chip_value()`` (``fastest``), its best SGLang-family
    value (``sglang``; ``has_sglang`` says whether it has an SGLang line at all), each of
    ``COLUMN_CHIPS``'s, and each chip of another vendor (``others``, by chip)."""
    vendors = labels.get("vendor", {})
    major = {c for c, _ in COLUMN_CHIPS}
    other_chips = sorted({line["chip"] for line in lines.values()
                          if line["chip"] not in major and not is_amd(line["chip"], vendors)
                          and vendors.get(line["chip"]) not in MAJOR_VENDORS})
    return {
        "x": x,
        "fastest": chip_value(lines, AMD_CHIP, x),
        "sglang": chip_value(lines, AMD_CHIP, x, SGLANG),
        "has_sglang": any(line["chip"] == AMD_CHIP and family(line["engine"]) == SGLANG for line in lines.values()),
        "chips": {c: chip_value(lines, c, x) for c, _ in COLUMN_CHIPS},
        "others": {c: v for c in other_chips if (v := chip_value(lines, c, x))},
    }


def bound_mark(num: bool, den: bool) -> str:
    """The mark of ``num / den``, by which of the two is a lower bound: ``~`` both, ``≥`` only
    *num* (its real value can only be higher), ``≤`` only *den*."""
    return "~" if num and den else "≥" if num else "≤" if den else ""


def ratio_cell(num: dict | None, den: dict | None) -> str:
    """``num / den`` as ``1.23x`` with its ``bound_mark()``, ``—`` when one is missing."""
    if not num or not den:
        return "—"
    return f"{bound_mark(num['bound'], den['bound'])}{num['value'] / den['value']:.2f}x"


def throughput_text(v: dict | None) -> str:
    """``812``, ``2.6k``, ``27k``, ``≥121k``, ``1.23M``."""
    if not v:
        return "—"
    y = v["value"]
    text = (f"{y / 1e6:.2f}M" if y >= 999_500 else f"{y / 1000:.0f}k" if y >= 9_950
            else f"{y / 1000:.1f}k" if y >= 999.5 else f"{y:.0f}")
    return ("≥" if v["bound"] else "") + text


def table_cells(row: dict, lines: dict[str, dict], labels: dict) -> dict:
    """The table's cells of one model (``compare_model()``), as plain text: the fastest MI355X
    engine with its throughput (on a line of its own), SGLang against it, MI355X against each
    column chip and each other chip."""
    fastest = row["fastest"]
    engine = family_label(family(lines[fastest["key"]]["engine"]), labels) if fastest else "—"
    others = "; ".join(f"{SHORT_CHIP_NAMES.get(c) or chip_label(c, labels)} {ratio_cell(fastest, v)}"
                       for c, v in row["others"].items())
    return {
        "x": f"{row['x']:g} tok/s/user",
        "fastest": f"{engine}\n{throughput_text(fastest)} tok/s/chip" if fastest else "—",
        "sglang": ratio_cell(row["sglang"], fastest) if row["has_sglang"] else "no SGLang",
        "chips": {c: ratio_cell(fastest, row["chips"][c]) for c, _ in COLUMN_CHIPS},
        "others": others or "—",
    }


def preview_names(rows: list[tuple[dict, dict]], labels: dict) -> list[str]:
    """The results the table shows that InferenceX marks as a preview, by chip (and engine for a
    preview engine), in table order. *rows*: (``compare_model()``, lines) per model."""
    out = []
    for row, lines in rows:
        shown = [row["fastest"], *row["chips"].values(), *row["others"].values()]
        for v in shown:
            if not v or not is_preview(lines[v["key"]]):
                continue
            line = lines[v["key"]]
            name = chip_label(line["chip"], labels)
            if line["engine"].endswith(PREVIEW_ENGINE_SUFFIX):
                name += f" ({family_label(family(line['engine']), labels)})"
            if name not in out:
                out.append(name)
    return out


# ---------------------------------------------------------------------------
# SGLang's position
# ---------------------------------------------------------------------------

def measured_best(lines: list[dict], x: float) -> float | None:
    """The highest throughput at *x* among *lines* measured there (never a bound)."""
    return max((value_at(line["front"], x)[0] for line in lines
                if line["front"] and line["front"][0][0] <= x <= line["front"][-1][0]), default=None)


def range_ratio(num: list[dict], den: list[dict]) -> dict | None:
    """How the best of *num*'s lines compares with the best of *den*'s: the geometric mean of the
    throughput ratio at ``POSITION_SAMPLES`` interactivity values over the range both were
    measured in (``lo``, ``hi``). None when the ranges do not meet."""
    num, den = [line for line in num if line["front"]], [line for line in den if line["front"]]
    if not num or not den:
        return None
    lo = max(min(line["front"][0][0] for line in side) for side in (num, den))
    hi = min(max(line["front"][-1][0] for line in side) for side in (num, den))
    if hi < lo or lo <= 0:
        return None
    step = (math.log(hi) - math.log(lo)) / (POSITION_SAMPLES - 1)
    xs = [lo] if hi == lo else [lo, *(math.exp(math.log(lo) + step * i) for i in range(1, POSITION_SAMPLES - 1)), hi]
    logs = [math.log(a / b) for x in xs if (a := measured_best(num, x)) and (b := measured_best(den, x))]
    return {"ratio": math.exp(sum(logs) / len(logs)), "lo": lo, "hi": hi} if logs else None


def _scales(lines: list[dict]) -> set[str]:
    """How *lines* are deployed: on one node, or over more (multi-node, disaggregated)."""
    return {"node" if d == "single-node" else "rack" for line in lines for d in line["deploy"] if d != "offload"}


def nearest(mine: list[dict], others: list[dict]) -> tuple[list[dict], str]:
    """Of *others*, the lines nearest to *mine* like for like: of the same precision if there are
    any, then of the same scale (``_scales()``). With what still differs, in words."""
    precisions = {line["precision"] for line in mine}
    same = [line for line in others if line["precision"] in precisions]
    notes = [] if same else ["/".join(sorted({line["precision"].upper() for line in others}))]
    others = same or others
    scales = _scales(mine)
    same = [line for line in others if not scales or _scales([line]) & scales]
    if not same and others:
        notes.append("multi-node" if "rack" in _scales(others) else "single-node")
    return same or others, ", ".join(notes)


def sglang_position(model: str, lines: dict[str, dict], before: dict | None, labels: dict) -> list[dict]:
    """SGLang's standing on each chip of ``SAME_GENERATION`` that has a result of *model*, a row
    per precision: against the fastest other engine on the chip (``OTHER_ENGINES``) and against
    each of ``RIVAL_ENGINES`` on each NVIDIA chip of the generation, the ``nearest()`` lines. A
    cell is its ``range_ratio()`` with a ``note`` and, when it moved ``CHANGE_MIN_PCT`` or more,
    the last report's (``was``). *before*: the ``sglang`` part of that one's ``compare_record()``."""
    rows, before = [], before or {}
    for chip, name, rivals in SAME_GENERATION:
        on_chip = [line for line in lines.values() if line["chip"] == chip]
        mine = [line for line in on_chip if family(line["engine"]) == SGLANG]
        for precision in sorted({line["precision"] for line in mine}):
            sgl = [line for line in mine if line["precision"] == precision]
            cells = {}
            other = [line for line in on_chip if family(line["engine"]) != SGLANG and line["precision"] == precision]
            against = [(OTHER_ENGINES, other, "")]
            for rival, _ in rivals:
                for fam, _ in RIVAL_ENGINES:
                    found, note = nearest(sgl, [line for line in lines.values()
                                                if line["chip"] == rival and family(line["engine"]) == fam])
                    against.append((f"{rival}|{fam}", found, note))
            for key, found, note in against:
                r = range_ratio(sgl, found)
                if not r:
                    continue
                was = before.get(f"{chip}|{precision}|{key}")
                moved = was and abs(r["ratio"] / was - 1) * 100 >= CHANGE_MIN_PCT
                cells[key] = {**r, "note": note, "was": was if moved else None}
            rows.append({"model": model, "chip": chip, "chip_name": name, "precision": precision,
                         "precision_name": labels.get("precision", {}).get(precision) or precision.upper(),
                         "drafters": model in DIFFERENT_DRAFTERS, "cells": cells})
    return rows


def position_record(rows: list[dict]) -> dict[str, float]:
    """What a snapshot keeps of ``sglang_position()``'s rows: each ratio."""
    return {f"{r['chip']}|{r['precision']}|{key}": round(c["ratio"], 4) for r in rows for key, c in r["cells"].items()}


def position_name(row: dict, rows: list[dict]) -> str:
    """The row's model, with its precision when the chip has the model in several."""
    several = sum(r["model"] == row["model"] and r["chip"] == row["chip"] for r in rows) > 1
    return f"{row['model']} {row['precision_name']}" if several else row["model"]


def position_summary(rows: list[dict], missing: list[str]) -> list[str]:
    """SGLang on MI355X in a few sentences: how often it leads the other engines there, where it
    is strongest, its largest gaps, and the models it has no result of (*missing*)."""
    mine = [r for r in rows if r["chip"] == AMD_CHIP and OTHER_ENGINES in r["cells"]]
    ranked = sorted(mine, key=lambda r: -r["cells"][OTHER_ENGINES]["ratio"])
    leads = [r for r in ranked if r["cells"][OTHER_ENGINES]["ratio"] >= 1]
    trails = [r for r in reversed(ranked) if r["cells"][OTHER_ENGINES]["ratio"] < 1]

    def names(some: list[dict]) -> str:
        return ", ".join(f"{position_name(r, rows)} ({r['cells'][OTHER_ENGINES]['ratio']:.2f}x)" for r in some)

    out = []
    if mine:
        out.append(f"Against the other engines on MI355X: SGLang leads in {len(leads)} of {len(mine)} "
                   f"comparisons and trails in {len(trails)}.")
    if leads:
        out.append(f"Strongest: {names(leads[:GAPS_SHOWN])}.")
    if trails:
        out.append(f"Largest gaps: {names(trails[:GAPS_SHOWN])}.")
    if missing:
        out.append(f"No SGLang result on MI355X yet: {', '.join(missing)}.")
    return out


# ---------------------------------------------------------------------------
# Since last time
# ---------------------------------------------------------------------------

def compare_record(model: str, lines: dict[str, dict], vendors: dict, saved: int | None = None) -> dict:
    """What a snapshot keeps of one model for the next report's ``since_last_time()``: the
    interactivity it was compared at (``x``, ``compare_at()``), each line of an AMD chip with its
    row ids, newest date and Pareto points (``lines``), and every other chip's ``chip_value()``
    at ``x`` with whether it is a lower bound (``rivals``): another chip's change is only known at
    the interactivity it was read at."""
    x = compare_at(model, lines, saved)
    rivals = sorted({line["chip"] for line in lines.values() if not is_amd(line["chip"], vendors)})
    return {
        "x": x,
        "lines": {k: {"ids": list(line["ids"]), "date": line["date"], "front": line["front"]}
                  for k, line in sorted(lines.items()) if is_amd(line["chip"], vendors)},
        "rivals": {c: [round(v["value"], 1), v["bound"]] for c in rivals if (v := chip_value(lines, c, x))},
    }


def empty_record() -> dict:
    """The ``compare_record()`` of a model InferenceX had no result of: every one now is new."""
    return {"x": None, "lines": {}, "rivals": {}}


def _families(record: dict[str, dict], x: float) -> dict[tuple[str, str], dict]:
    """The AMD chips' engine families in the ``lines`` of a ``compare_record()``, by (chip,
    family): their row ids, newest date, best value at *x* with whether it is a lower bound
    (``value_at()``), and the row ids and newest date of each precision."""
    out: dict[tuple, dict] = {}
    for key, line in record.items():
        chip, engine, _, precision = key.split("|")
        f = out.setdefault((chip, family(engine)), {"ids": set(), "date": "", "value": None, "precisions": {}})
        p = f["precisions"].setdefault(precision, {"ids": set(), "date": ""})
        for seen in (f, p):
            seen["ids"] |= set(line["ids"])
            seen["date"] = max(seen["date"], line["date"])
        v = value_at(line["front"], x)
        if v and (f["value"] is None or v[0] > f["value"][0]):
            f["value"] = v
    return out


def _family_order(fam: str) -> tuple:
    names = [k for k, _ in ENGINE_FAMILIES]
    return (names.index(fam) if fam in names else len(names), fam)


def _chip_family_order(key: tuple[str, str]) -> tuple:
    return (key[0], _family_order(key[1]))


def _md(day: str) -> str:
    return day[5:10]


def _new_dates(fam: dict, new: set, several: bool, labels: dict) -> str:
    """When a family's new rows (*new*, their ids) are from: its newest result's date; for a
    model of *several* precisions, each precision with new rows and its newest date."""
    if not several:
        return _md(fam["date"])
    return ", ".join(f"{labels.get('precision', {}).get(p) or p.upper()} {_md(seen['date'])}"
                     for p, seen in sorted(fam["precisions"].items()) if seen["ids"] & new)


def change_text(name: str, before: tuple | list | None, now: tuple | list | None) -> str | None:
    """``<name> -10%`` when the value moved ``CHANGE_MIN_PCT`` or more, else None. *before* and
    *now*: a value and whether it is a lower bound; a change of or to a bound has the
    ``bound_mark()`` of now against before (``B300 ~+20%``: neither was measured there)."""
    if not before or not now or not before[0] or not now[0]:
        return None
    pct = (now[0] / before[0] - 1) * 100
    return f"{name} {bound_mark(now[1], before[1])}{pct:+.0f}%" if abs(pct) >= CHANGE_MIN_PCT else None


def rival_changes(row: dict, before: dict, labels: dict) -> list[str]:
    """``<Chip> ±N%`` for each other chip of the table (``compare_model()``'s columns, then its
    other vendors') whose value moved since the record *before*; none when that one was read at
    another interactivity."""
    if before.get("x") != row["x"]:
        return []
    old, columns = before.get("rivals") or {}, dict(COLUMN_CHIPS)
    out = []
    for chip, v in [*row["chips"].items(), *row["others"].items()]:
        name = columns.get(chip) or SHORT_CHIP_NAMES.get(chip) or chip_label(chip, labels)
        text = change_text(name, old.get(chip), (v["value"], v["bound"]) if v else None)
        if text:
            out.append(text)
    return out


def warnings_of(row: dict, lines: dict[str, dict], day: date, labels: dict) -> list[str]:
    """What is worth a warning every day it holds, of MI355X only: no SGLang line; its newest
    SGLang result older than ``STALE_DAYS``, with the families that have a newer one; the fastest
    engine a preview."""
    newest: dict[str, str] = {}
    for line in lines.values():
        if line["chip"] == AMD_CHIP:
            fam = family(line["engine"])
            newest[fam] = max(newest.get(fam, ""), line["date"])
    out = []
    if SGLANG not in newest:
        out.append("⚠ no SGLang results on MI355X yet")
    elif newest[SGLANG]:
        age = (day - date.fromisoformat(newest[SGLANG][:10])).days
        if age > STALE_DAYS:
            newer = [f"{family_label(fam, labels)} has one from {_md(newest[fam])}"
                     for fam in sorted(newest, key=_family_order) if fam != SGLANG and newest[fam] > newest[SGLANG]]
            out.append(f"⚠ the newest SGLang result is from {_md(newest[SGLANG])}, {age} days ago"
                       + ("; " + ", ".join(newer) if newer else ""))
    fastest = row["fastest"]
    if fastest and is_preview(lines[fastest["key"]]):
        out.append(f"⚠ InferenceX marks {family_label(family(lines[fastest['key']]['engine']), labels)}, "
                   "the fastest engine on MI355X here, as a preview that may still change")
    return out


def since_last_time(model: str, row: dict, lines: dict[str, dict], before: dict | None, day: date,
                    labels: dict) -> dict:
    """What changed for *model* since the last report (*before*: its ``compare_record()``, the
    ``empty_record()`` of a model InferenceX has listed since; None when it is unknown:
    InferenceX did not answer for it), at the interactivity of *row* (``compare_model()``):

    - bullets: each AMD chip's engine family whose lines now hold rows the last report's did not
      (or a new family), with when they are from (``_new_dates()``), then ``warnings_of()``;
    - the table's cell: the change of MI355X's best value of each family that had one before and
      has one now (new rows or not: InferenceX also revises rows), its families with no result
      left, then each other chip's change (``rival_changes()``), then MI355X's new results.

    Returns the bullets (``<Model>: …``), the cell, ``warned``, and ``changed``: whether MI355X's
    published values changed, new rows or not."""
    vendors, x = labels.get("vendor", {}), row["x"]
    news, cell_news, changes, changed = [], [], [], False
    if before is not None:
        now = _families(compare_record(model, lines, vendors, x)["lines"], x)
        old = _families(before.get("lines") or {}, x)
        several = len({line["precision"] for line in lines.values()}) > 1
        for chip, fam in sorted(now, key=_chip_family_order):
            f, o = now[chip, fam], old.get((chip, fam))
            new = f["ids"] - (o["ids"] if o else set())
            name = f"{chip_label(chip, labels)} {family_label(fam, labels)}"
            if new:
                news.append(f"new {name} results ({_new_dates(f, new, several, labels)})")
            if chip != AMD_CHIP:
                continue
            if new:
                cell_news.append(f"new {name} results ({_md(f['date'])})")
            text = change_text(name, o["value"], f["value"]) if o else None
            if text:
                changes.append(text)
        changes += [f"{chip_label(chip, labels)} {family_label(fam, labels)} results withdrawn"
                    for chip, fam in sorted(set(old) - set(now), key=_chip_family_order) if chip == AMD_CHIP]
        changed = bool(changes)
        changes += rival_changes(row, before, labels)
    else:
        news.append("no earlier results to compare with")
    warnings = warnings_of(row, lines, day, labels)
    return {"bullets": [f"{model}: {t}" for t in news + warnings],
            "cell": "; ".join(changes + cell_news) or ("no change" if before is not None else "—"),
            "warned": bool(warnings), "changed": changed}


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------

def envelope(lines: list[dict]) -> list:
    """The best-engine envelope of one chip's *lines*: at each sampled interactivity (every
    line's own points, and ``ENVELOPE_SAMPLES`` log-spaced ones over their range) the highest
    ``value_at()`` among the lines whose measured range covers it, never a bound, and the index
    of the line it is of. A stretch no line covers is a ``None`` (a gap in the drawn line)."""
    fronts = [(i, line["front"]) for i, line in enumerate(lines) if line["front"]]
    if not fronts:
        return []
    lo, hi = min(f[0][0] for _, f in fronts), max(f[-1][0] for _, f in fronts)
    xs = {p[0] for _, f in fronts for p in f}
    if hi > lo:
        step = (math.log(hi) - math.log(lo)) / (ENVELOPE_SAMPLES - 1)
        xs |= {math.exp(math.log(lo) + step * i) for i in range(1, ENVELOPE_SAMPLES - 1)}
    out: list = []
    for x in sorted(xs):
        vals = [(v[0], -i) for i, f in fronts if f[0][0] <= x <= f[-1][0] and (v := value_at(f, x))]
        if vals:
            y, i = max(vals)
            out.append([round(x, 2), round(y, 1), -i])
        elif out and out[-1] is not None:
            out.append(None)
    return out


def _precision_sets(lines: dict[str, dict], chip: str) -> list[tuple[str, dict[str, dict]]]:
    """*chip*'s lines for every set of its precisions, the page drawing the one of the precisions
    switched on: (the sorted precisions joined with commas, the lines)."""
    mine = {k: line for k, line in sorted(lines.items()) if line["chip"] == chip}
    precisions = sorted({line["precision"] for line in mine.values()})
    out = []
    for mask in range(1, 2 ** len(precisions)):
        chosen = [p for i, p in enumerate(precisions) if mask >> i & 1]
        out.append((",".join(chosen), {k: line for k, line in mine.items() if line["precision"] in chosen}))
    return out


def envelopes(lines: dict[str, dict], chip: str, index: dict[str, int]) -> dict[str, list]:
    """``envelope()`` of *chip*'s lines for each of its ``_precision_sets()``, each point with its
    line's place on the page (*index*)."""
    out = {}
    for precisions, mine in _precision_sets(lines, chip):
        keys = list(mine)
        out[precisions] = [p and [p[0], p[1], index[keys[p[2]]]] for p in envelope(list(mine.values()))]
    return out


def bounds(lines: dict[str, dict], chip: str, x: float, index: dict[str, int]) -> dict[str, list]:
    """Where the table's value of *chip* at *x* (``chip_value()``) is a lower bound, which no drawn
    line passes through: that value, the interactivity its line begins at, and the line's place
    on the page (*index*), for each of its ``_precision_sets()``."""
    out = {}
    for precisions, mine in _precision_sets(lines, chip):
        v = chip_value(mine, chip, x)
        if v and v["bound"]:
            out[precisions] = [lines[v["key"]]["front"][0][0], v["value"], index[v["key"]]]
    return out


def _line_row(line: dict) -> list:
    return [line["chip"], line["engine"], line["spec"], line["precision"], line["date"], line["deploy"],
            is_preview(line), line["front"]]


def model_page_data(name: str, x: float, lines: dict[str, dict], before: dict | None, labels: dict) -> dict:
    """One model on the page: every line of AMD chips, every line of the other chips with each
    chip's ``envelopes()``, the compared interactivity with the ``bounds()`` there of MI355X and
    of the other chips, and the last report's MI355X lines
    (*before*: the ``lines`` of its ``compare_record()``) whose points differ from today's (drawn
    dashed as the previous result)."""
    vendors = labels.get("vendor", {})
    order = sorted(lines, key=lambda k: (not is_amd(lines[k]["chip"], vendors), k))
    index = {k: i for i, k in enumerate(order)}
    rivals = sorted({line["chip"] for line in lines.values() if not is_amd(line["chip"], vendors)})
    previous = []
    for k, old in sorted((before or {}).items()):
        if k.startswith(AMD_CHIP + "|") and (lines.get(k) or {}).get("front") != old["front"]:
            chip, engine, spec, precision = k.split("|")
            previous.append([chip, engine, spec, precision, old["date"], old["front"]])
    return {
        "name": name, "x": x,
        "lines": [_line_row(lines[k]) for k in order],
        "envelopes": {chip: envelopes(lines, chip, index) for chip in rivals},
        "bounds": {chip: b for chip in [AMD_CHIP, *rivals] if (b := bounds(lines, chip, x, index))},
        "previous": previous,
    }


def page_data(models: list[dict], labels: dict, day: date) -> dict:
    """The page's data: each model (``model_page_data()``), and the display names of the chips
    (with their vendors), engines (with their family) and precisions the models use."""
    chips = sorted({r[0] for m in models for r in m["lines"]})
    engines = sorted({r[1] for m in models for r in m["lines"]} | {r[1] for m in models for r in m["previous"]})
    precisions = sorted({r[3] for m in models for r in m["lines"]})
    return {
        "day": day.isoformat(),
        "models": models,
        "chips": {c: [chip_label(c, labels), labels.get("vendor", {}).get(c) or ("AMD" if c == AMD_CHIP else "Other")]
                  for c in chips},
        "engines": {e: [strip_footnotes(labels.get("framework", {}).get(e) or e), family(e),
                        family_label(family(e), labels)] for e in engines},
        "precisions": {p: labels.get("precision", {}).get(p) or p.upper() for p in precisions},
        "defaults": list(DEFAULT_RIVALS),
    }


def _script_json(data) -> str:
    """*data* as JSON inside a ``<script>``: with no ``<`` left, nothing in it can close the
    element, nor open a comment or a script that would keep it from closing."""
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")


def render_page(data: dict, template: str | None = None) -> str:
    """The self-contained page: the template with *data* inlined. No request leaves it."""
    template = template if template is not None else TEMPLATE.read_text(encoding="utf-8")
    return template.replace("/*DATA*/null", _script_json(data), 1)


def shot_state(model: str) -> str:
    """The page state a model's screenshot shows: SGLang and vLLM on ``SHOT_RIVALS``, on a log
    scale, controls hidden."""
    return f"m={quote(model, safe='')}&c={','.join(SHOT_RIVALS)}&e=sv&y=log&shot=1"


def plan_shots(data: dict, template: str) -> list[dict]:
    """One screenshot per model of the page, each under ``compare/<hash>.png``, the hash of what
    it draws: the template, the model's data and the names it shows, the state and the viewport.
    An unchanged chart is not taken again."""
    shared = {k: data[k] for k in ("chips", "engines", "precisions", "defaults")}
    plans = []
    for m in data["models"]:
        state = shot_state(m["name"])
        drawn = json.dumps([m, shared, state, SHOT_VIEWPORT], sort_keys=True, ensure_ascii=False)
        digest = hashlib.sha256(template.encode("utf-8") + b"\n" + drawn.encode("utf-8")).hexdigest()[:16]
        plans.append({"model": m["name"], "x": m["x"], "state": state, "path": f"compare/{digest}.png"})
    return plans


# ---------------------------------------------------------------------------
# The day's comparison
# ---------------------------------------------------------------------------

def compare_report(models: list[str], lines: dict[str, dict], before: dict[str, dict], day: date,
                   labels: dict) -> dict:
    """The every-engine comparison of the tracked *models* (in report order), from their lines
    (by model; a model InferenceX did not answer for has none) and the baseline's records
    (*before*, ``compare_record()`` by model): the table's ``rows`` (models with an MI355X
    result), the *Since last time* ``bullets``, the preview results shown (``previews``), the
    ``page`` data (models with a result on an AMD chip), the newest result's date
    (``data_date``), the ``record`` the day's snapshot keeps (a model not read today keeps its
    last one), and SGLang's ``position`` (``sglang_position()``) with its ``position_summary``."""
    rows, bullets, shown, pages, record, position, missing = [], [], [], [], {}, [], []
    vendors = labels.get("vendor", {})
    for name in models:
        mine, old = lines.get(name), before.get(name)
        if mine is None:
            if old is not None:
                record[name] = old
            continue
        # The last report's interactivity is kept only if it was chosen from MI355X results.
        had_amd = any(k.startswith(AMD_CHIP + "|") for k in (old or {}).get("lines") or {})
        record[name] = compare_record(name, mine, vendors, old.get("x") if had_amd else None)
        x = record[name]["x"]
        standing = sglang_position(name, mine, (old or {}).get("sglang"), labels)
        record[name]["sglang"] = position_record(standing)
        position += standing
        if mine and not any(r["chip"] == AMD_CHIP for r in standing):
            missing.append(name)
        if any(is_amd(line["chip"], vendors) for line in mine.values()):
            pages.append(model_page_data(name, x, mine, (old or {}).get("lines"), labels))
        if not has_amd_result(mine):
            continue
        row = compare_model(mine, x, labels)
        since = since_last_time(name, row, mine, old, day, labels)
        rows.append({"model": name, "x": x, "cells": table_cells(row, mine, labels), "since": since})
        bullets += since["bullets"]
        shown.append((row, mine))
    dates = [line["date"] for mine in lines.values() for line in mine.values() if line["date"]]
    return {"rows": rows, "bullets": bullets, "previews": preview_names(shown, labels),
            "page": page_data(pages, labels, day), "data_date": max(dates)[:10] if dates else "", "record": record,
            "position": position, "position_summary": position_summary(position, missing)}
