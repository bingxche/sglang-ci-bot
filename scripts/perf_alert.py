#!/usr/bin/env python3
"""Teams alert of the day's InferenceX Daily Report: what moved MI355X, and where it stands
against B200 and B300, as one Adaptive Card in the AMD CI alert chat.

The alert reads the day's ``[InferenceX Daily Report]`` issue, which ``perf_report.py`` wrote, and
nothing else, so it can never say something the report does not:

1. finds the day's issue (``perf_report.find_report_issue()``) and reads its sections back
   (``parse_report()``): the day's summary, the changes by priority, MI355X's ratios, the charts;
2. builds the card (``build_card()``): changes first (high and medium one by one, low in short),
   then every ratio (green: MI355X is ahead or level), then the charts of the most important
   changes. A card over ``CARD_MAX_BYTES`` shows less of its lists, and says how much it left out;
3. keeps a copy of each chart Teams can show on the ``perf-report`` branch (``teams_image()``:
   Teams shows no image over 1024 px);
4. posts it to the chat's webhook, once a day: a comment with ``MARKER`` on the issue says it went
   out.

Nothing is sent unless ``PERF_REPORT_TEAMS`` is ``post``: by default the card is only written to
``--out``. The card mentions nobody.
"""

import argparse
import html
import io
import json
import logging
import os
import re
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

import requests

from perf_report import BRANCH, INFERENCEX, GitHubReportStore, find_report_issue
from utils import GH_RETRY_DELAYS, GH_RETRY_STATUSES, gh_get, gh_headers, post_comment, redact_secrets

log = logging.getLogger("perf_alert")

MODES = ("dry-run", "post", "off")
MARKER = "<!-- perf-report-teams: {day} -->"
# Who may say the alert went out: anyone can comment on a public repo's issue.
MARKER_AUTHORS = {"OWNER", "MEMBER", "COLLABORATOR"}
MARKER_BOT = "github-actions[bot]"

# Teams refuses a webhook card over about 28 KB, and shows no image over 1024 px a side.
CARD_MAX_BYTES = 24_000
IMAGE_MAX_PX = 1000
IMAGE_WAIT_SECS = 120
CHARTS_MAX = 2
# The model whose chart is shown on a day on which nothing changed.
QUIET_DAY_MODEL = "DeepSeek-V4.1-Flash"
TODAY_CHARS = 700
TODO_CHARS = 220
# Rows shown of each list, most first: the first step whose card fits is sent.
SHRINK = ({"main": 12, "low": 6, "table": 40}, {"main": 8, "low": 3, "table": 25},
          {"main": 5, "low": 0, "table": 12}, {"main": 3, "low": 0, "table": 0})
PRIORITY_MARKS = {"high": "🔴", "medium": "🟠", "low": "⚪"}

_LINK_RE = re.compile(r"!?\[((?:\\.|[^\[\]\\])*(?:\[(?:\\.|[^\[\]\\])*\](?:\\.|[^\[\]\\])*)*)\]\([^()\s]*\)")
_EVENT_RE = re.compile(r"^- \*\*(?P<curve>.+?)\*\*: (?P<change>.+)$")
_CURVE_RE = re.compile(r"^(?P<model>.+?)(?: \([^()]*\))? · (?P<workload>[^·]+) · (?P<gpu>\S+) (?P<framework>.+?) \([^()]*\)$")
_PR_RE = re.compile(r"\[([\w./-]+#\d+)\]\((https://github\.com/[\w.-]+/[\w.-]+/pull/\d+)\) (?=[*(])")
_CHART_RE = re.compile(r"^### (?P<title>.+)\n\n(?:!\[[^\]]*\]\((?P<image>\S+)\)|.*)\n\n\[Open on InferenceX\]\((?P<url>\S+)\)", re.M)


class AlertError(RuntimeError):
    """The alert cannot go out; the message is for the job's log."""


# ---------------------------------------------------------------------------
# Reading the report back
# ---------------------------------------------------------------------------
def plain(text: str) -> str:
    """The report's Markdown as plain words for a card: links are their labels, and the escapes and
    zero-width spaces that keep GitHub from linking are gone. What they kept from being Markdown or
    a link stays none in Teams either."""
    text = _LINK_RE.sub(r"\1", text)
    text = re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", text).replace("\u200b", "").replace("`", "").replace("**", "")
    text = html.unescape(text)
    text = re.sub(r"\]\s*\(", "] (", re.sub(r"https?://", "", text))
    return " ".join(text.replace("<", "‹").replace(">", "›").replace("*", "∗").split())


def shorten(text: str, limit: int) -> str:
    """*text* up to *limit* characters: whole sentences when at least half of it is, else words."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    ends = [m.end() for m in re.finditer(r"[.!?](?=\s)", cut)]
    if ends and ends[-1] >= limit // 2:
        return cut[:ends[-1]] + " …"
    return cut.rsplit(" ", 1)[0].rstrip(",;:") + " …"


def _section(body: str, heading: str) -> str:
    m = re.search(rf"^## {heading}.*?$(.*?)(?=^## |\Z)", body, re.M | re.S)
    return m[1] if m else ""


def _events(impact: str) -> list[dict]:
    """The changes of the Perf impact section, in its order (highest priority first)."""
    found, priority = [], None
    for line in impact.splitlines():
        level = re.match(r"(?:### |<details><summary><b>)(High|Medium|Low) priority \(\d+\)", line)
        if level:
            priority = level[1].lower()
        elif priority and (m := _EVENT_RE.match(line)):
            found.append({"priority": priority, "curve": plain(m["curve"]), "change": plain(m["change"]),
                          "reason": "", "prs": [], "todo": ""})
        elif found and line.startswith("  - *Ranked "):
            found[-1]["reason"] = plain(line.split(":*", 1)[-1])
        elif found and line.startswith("  - **PRs**: "):
            found[-1]["prs"] = list(dict.fromkeys(_PR_RE.findall(line)))
        elif found and line.startswith("  - **To do**: "):
            found[-1]["todo"] = plain(line.split(": ", 1)[1])
    return found


def _rows(section: str) -> list[dict]:
    """The rows of the MI355X vs B200 / B300 table."""
    rows = []
    for line in section.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split(" | ")]
        if len(cells) != 5 or cells[0] == "Model" or set(line) <= set("|-: "):
            continue
        ratios = []
        for cell in cells[3:]:
            m = re.match(r"\*\*(\d+\.\d+)×\*\*", cell)
            was = re.search(r"\(was (\d+\.\d+×)", cell)
            ratios.append({"ratio": float(m[1]), "text": f"{m[1]}×", "was": was[1] if was else ""} if m else None)
        rows.append({"model": plain(cells[0]), "workload": plain(cells[1]), "framework": plain(cells[2]), "ratios": ratios})
    return rows


def parse_report(body: str) -> dict:
    """The report issue's body as data. Raises ``AlertError`` when it is not a finished report
    (a new issue holds one line until its report is written) or its layout is not the one
    ``perf_report.render_report()`` writes: an alert that quietly lost a section would read as
    good news."""
    body = body.replace("\r\n", "\n")
    rows = _rows(_section(body, "MI355X vs B200 / B300"))
    changes = _section(body, "Changes since ")
    if not rows or not changes:
        raise AlertError("the issue holds no finished report (no changes section, or no MI355X vs B200 / B300 table)")
    impact = _section(body, "Perf impact")
    events = _events(impact)
    counted = sum(int(n) for n in re.findall(r"^(?:### |<details><summary><b>)(?:High|Medium|Low) priority \((\d+)\)", impact, re.M))
    quiet = "No tracked curve changed since " in changes
    if counted != len(events) or quiet == bool(events):
        raise AlertError(f"read {len(events)} changes of the report's {counted}: its layout is not the one this script reads")
    today = re.search(r"^\*\*Today:\*\* (.+)$", impact, re.M)
    unread = re.search(r"^> InferenceX did not answer for (.+?): its curves", body, re.M)
    since = re.search(r"^## Changes since (\S+)", body, re.M)
    charts = []
    for m in _CHART_RE.finditer(_section(body, "Charts")):
        parts = m["title"].split(" · ")
        if m["image"] and len(parts) == 4:
            charts.append({"title": m["title"], "key": (parts[0], f"{parts[1]} {parts[2]}", parts[3]),
                           "image": m["image"], "url": m["url"]})
    return {"since": since[1], "today": plain(today[1]) if today else "", "events": events, "rows": rows,
            "charts": charts, "unread": plain(unread[1]) if unread else "",
            "agent_failed": "**The Claude Code agent did not work**" in impact}


def pick_charts(report: dict) -> list[dict]:
    """The charts to show: those of the changed curves, highest priority first; on a day without a
    change, ``QUIET_DAY_MODEL``'s first, else the report's first."""
    charts = {c["key"]: c for c in reversed(report["charts"])}
    picked = []
    for e in report["events"]:
        m = _CURVE_RE.match(e["curve"])
        chart = charts.get((m["model"], m["workload"], m["framework"])) if m else None
        if chart and chart not in picked:
            picked.append(chart)
    if not picked:
        picked = [c for c in report["charts"] if c["key"][0] == QUIET_DAY_MODEL][:1] or report["charts"][:1]
    return picked[:CHARTS_MAX]


# ---------------------------------------------------------------------------
# The card
# ---------------------------------------------------------------------------
def _text(text: str, **more) -> dict:
    return {"type": "TextBlock", "text": text, "wrap": True, **more}


def _row(cells: list[dict], **more) -> dict:
    return {"type": "ColumnSet", "spacing": "Small", **more,
            "columns": [{"type": "Column", "width": w, "items": [c]} for w, c in zip((5, 5, 3, 3), cells)]}


def _ratio_cell(r: dict | None) -> dict:
    if not r:
        return _text("—", size="Small", isSubtle=True)
    return _text(f"**{r['text']}**" + (f" (was {r['was']})" if r["was"] else ""), size="Small",
                 color="Good" if r["ratio"] >= 1 else "Attention")


def _event_text(n: int, e: dict) -> str:
    lines = [f"**{n}. {e['curve']}**: {e['change']}"]
    if e["reason"]:
        lines.append(f"Ranked {e['priority']}: {e['reason']}")
    if e["prs"]:
        lines.append("PRs: " + ", ".join(f"[{label}]({url})" for label, url in e["prs"][:4]))
    if e["todo"]:
        lines.append(f"To do: {shorten(e['todo'], TODO_CHARS)}")
    return "\n\n".join(lines)


def _card(day: date, report: dict, issue_url: str, images: list[dict], show: dict) -> dict:
    events, rows = report["events"], report["rows"]
    tiers = {p: [e for e in events if e["priority"] == p] for p in PRIORITY_MARKS}
    counts = " · ".join(f"{len(t)} {p} priority" for p, t in tiers.items() if t)
    changed = f"{len(events)} curve{'s' * (len(events) != 1)} changed since {report['since']}: {counts}" if events else \
        f"No tracked curve changed since {report['since']}"
    body = [_text(f"📈 InferenceX daily — MI355X vs B200 / B300 · {day}", size="Large", weight="Bolder"),
            _text(changed, spacing="None", isSubtle=True)]
    if report["unread"]:
        body.append(_text(f"⚠️ InferenceX did not answer for {report['unread']}: its numbers are the last report's.",
                          color="Warning"))
    if report["today"]:
        body.append(_text(f"**Today:** {shorten(report['today'], TODAY_CHARS)}"))
    if report["agent_failed"]:
        body.append(_text("⚠️ The analysis agent did not work today: the numbers have no why.", color="Warning"))
    n = 0
    for p, tier in tiers.items():
        if not tier:
            continue
        shown = tier[:show["low" if p == "low" else "main"]]
        body.append(_text(f"{PRIORITY_MARKS[p]} {p.title()} priority ({len(tier)})", weight="Bolder", spacing="Medium"))
        for e in shown:
            n += 1
            body.append(_text(f"**{n}.** {e['curve']}: {e['change']}" if p == "low" else _event_text(n, e),
                              size="Small", spacing="Small"))
        if len(shown) < len(tier):
            body.append(_text(f"{len(tier) - len(shown)} more in the [full report]({issue_url})", size="Small",
                              spacing="Small", isSubtle=True))
    if show["table"]:
        body += [_text("MI355X vs B200 / B300", weight="Bolder", spacing="Large"),
                 _text("Throughput per GPU at equal interactivity, on the same framework. Green: MI355X is ahead or level.",
                       size="Small", isSubtle=True, spacing="None"),
                 _row([_text(h, size="Small", weight="Bolder") for h in ("Model", "Workload", "vs B200", "vs B300")])]
        last = None
        for r in rows[:show["table"]]:
            body.append(_row([_text(r["model"] if r["model"] != last else " ", size="Small", weight="Bolder"),
                              _text(f"{r['workload']} · {r['framework']}", size="Small"),
                              *(_ratio_cell(x) for x in r["ratios"])],
                             separator=r["model"] != last))
            last = r["model"]
    if len(rows) > show["table"]:
        body.append(_text(f"{len(rows) - show['table']} more comparisons in the [full report]({issue_url})", size="Small",
                          isSubtle=True))
    for c in images:
        body += [_text(f"{c['title']} · [open the chart]({c['url']})", weight="Bolder", size="Small", spacing="Large"),
                 {"type": "Image", "url": c["image"], "altText": f"InferenceX chart: {c['title']}", "size": "Stretch",
                  "spacing": "Small", "msteams": {"allowExpand": True}}]
    return {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard", "version": "1.4",
            "msteams": {"width": "Full"}, "body": body,
            "actions": [{"type": "Action.OpenUrl", "title": "Full report", "url": issue_url},
                        {"type": "Action.OpenUrl", "title": "InferenceX", "url": INFERENCEX}]}


def message(card: dict) -> dict:
    """The card as the webhook takes it."""
    return {"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive",
                                                "contentUrl": None, "content": card}]}


def card_bytes(card: dict) -> int:
    return len(json.dumps(message(card)).encode("utf-8"))  # as requests sends it: non-ASCII escaped


def build_card(day: date, report: dict, issue_url: str, images: list[dict]) -> dict:
    """The day's card, with as much of its lists as fits ``CARD_MAX_BYTES``."""
    for show in SHRINK:
        card = _card(day, report, issue_url, images, show)
        if card_bytes(card) <= CARD_MAX_BYTES:
            return card
    raise AlertError(f"the card is {card_bytes(card):,} bytes at its shortest, over {CARD_MAX_BYTES:,}")


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------
def shrink_png(data: bytes) -> bytes:
    """*data* scaled to at most ``IMAGE_MAX_PX`` a side, in 256 colours."""
    from PIL import Image
    img = Image.open(io.BytesIO(data)).convert("RGB")
    img.thumbnail((IMAGE_MAX_PX, IMAGE_MAX_PX), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    img.quantize(colors=256, dither=Image.Dither.NONE).save(out, "PNG", optimize=True)
    return out.getvalue()


def _served(url: str) -> bool:
    """Whether *url* answers, within ``IMAGE_WAIT_SECS``: a new file takes GitHub a moment."""
    deadline = time.monotonic() + IMAGE_WAIT_SECS
    while True:
        try:
            if requests.head(url, timeout=20).status_code == 200:
                return True
        except requests.RequestException:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(5)


def teams_image(chart: dict, store: GitHubReportStore, out: Path | None, write: bool) -> dict | None:
    """*chart* with an image Teams can show: a copy under ``teams/`` on the ``perf-report`` branch
    with the screenshot's own name, a hash of what it shows, so a copy once made is kept. Without
    *write* the copy only goes to *out*, and the card names the address it would have. None, with
    a warning, when there is no such image: the alert goes out without it."""
    try:
        prefix = store.url("images/")
        name = chart["image"].removeprefix(prefix)
        if not re.fullmatch(r"[0-9a-f]+\.png", name):
            raise ValueError(f"not an image of the {BRANCH} branch")
        path = f"teams/{name}"
        made = write and store.has(path)
        if not made:
            resp = gh_get(chart["image"], headers={})
            resp.raise_for_status()
            small = shrink_png(resp.content)
            if out:
                (out / name).write_bytes(small)
            if write:
                store.put_bytes(path, small, f"Teams copy of images/{name}")
        if write and not _served(store.url(path)):
            raise ValueError("GitHub does not serve the copy yet")
        return {**chart, "image": store.url(path)}
    except Exception as e:
        log.warning("no picture of %s: %s: %s", chart["title"], type(e).__name__, redact_secrets(str(e))[:200])
        return None


# ---------------------------------------------------------------------------
# Sending, once
# ---------------------------------------------------------------------------
def already_sent(token: str, repo: str, number: int, day: date) -> bool:
    marker = MARKER.format(day=day)
    for page in range(1, 100):
        resp = gh_get(f"https://api.github.com/repos/{repo}/issues/{number}/comments", headers=gh_headers(token),
                      params={"per_page": 100, "page": page})
        resp.raise_for_status()
        comments = resp.json()
        for c in comments:
            ours = (c.get("user") or {}).get("login") == MARKER_BOT or c.get("author_association") in MARKER_AUTHORS
            if ours and marker in (c.get("body") or ""):
                return True
        if len(comments) < 100:
            return False
    return False


def send(webhook: str, card: dict) -> None:
    """Post the card. Tried again only when Teams surely did not take it (no connection, 429, a
    server error): after a read timeout it may have. An error never names the webhook, whose URL
    is its password."""
    for delay in (*GH_RETRY_DELAYS, None):
        try:
            resp = requests.post(webhook, json=message(card), timeout=(10, 60), allow_redirects=False)
        except requests.ConnectTimeout:
            why = "no connection"
        except requests.RequestException as e:
            raise AlertError(f"the post to Teams failed ({type(e).__name__}); it may have gone out: look in the chat "
                             "before running this again") from None
        else:
            if resp.status_code in (200, 202):
                return
            why = f"HTTP {resp.status_code}"
            if resp.status_code != 429 and resp.status_code not in GH_RETRY_STATUSES:
                raise AlertError(f"Teams refused the card: {why}")
        if delay is None:
            raise AlertError(f"Teams did not take the card: {why}")
        log.warning("Teams: %s; again in %d s", why, delay)
        time.sleep(delay)


def run(token: str, repo: str, day: date, mode: str, webhook: str, out: Path | None = None, force: bool = False) -> str:
    """Build the day's alert and, in ``post`` mode, send it. Returns what was done."""
    number = find_report_issue(token, repo, day)
    if number is None:
        raise AlertError(f"no InferenceX Daily Report issue of {day}")
    post = mode == "post"
    if post and not webhook:
        raise AlertError("PERF_REPORT_TEAMS is post, but there is no TEAMS_WEBHOOK_URL secret")
    if post and not force and already_sent(token, repo, number, day):
        return f"the alert of {day} is already in Teams"
    resp = gh_get(f"https://api.github.com/repos/{repo}/issues/{number}", headers=gh_headers(token))
    resp.raise_for_status()
    report = parse_report(resp.json().get("body") or "")
    if out:
        out.mkdir(parents=True, exist_ok=True)
    store = GitHubReportStore(token, repo)
    images = [i for c in pick_charts(report) if (i := teams_image(c, store, out, write=post))]
    card = build_card(day, report, f"https://github.com/{repo}/issues/{number}", images)
    if out:
        (out / "teams-card.json").write_text(json.dumps(card, indent=1, ensure_ascii=False), encoding="utf-8")
    size = f"{card_bytes(card):,} bytes, {len(images)} charts"
    if not post:
        return f"dry run: the card of issue {number} ({size}) was not sent"
    send(webhook, card)
    try:
        post_comment(token, repo, number, f"{MARKER.format(day=day)}\nSent to the AMD CI alert chat in Teams.")
    except requests.RequestException as e:
        raise AlertError(f"the alert is in Teams, but issue {number} could not be marked ({type(e).__name__}): "
                         "running this again would send it twice") from None
    return f"sent the card of issue {number} ({size})"


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--date", help="the report's UTC day, YYYY-MM-DD (default: today)")
    ap.add_argument("--out", help="write the card (teams-card.json) and the charts' copies here")
    ap.add_argument("--dry-run", action="store_true", help="send nothing, whatever PERF_REPORT_TEAMS says")
    ap.add_argument("--force", action="store_true", help="send again a day already sent")
    args = ap.parse_args()
    mode = (os.environ.get("PERF_REPORT_TEAMS") or "dry-run").strip().lower()
    if mode not in MODES:
        print(f"ERROR: PERF_REPORT_TEAMS is {mode!r}, not one of {', '.join(MODES)}", file=sys.stderr)
        return 1
    if args.dry_run:
        mode = "dry-run"
    if mode == "off":
        log.info("PERF_REPORT_TEAMS is off: no alert")
        return 0
    token = os.environ.get("PERF_REPORT_TOKEN") or os.environ.get("GH_PAT") or os.environ.get("GITHUB_TOKEN") or ""
    if not token:
        print("ERROR: PERF_REPORT_TOKEN (or GH_PAT) must be set", file=sys.stderr)
        return 1
    try:
        day = date.fromisoformat(args.date) if args.date else datetime.now(timezone.utc).date()
        done = run(token, os.environ.get("BOT_REPO", "bingxche/sglang-ci-bot"), day, mode,
                   os.environ.get("TEAMS_WEBHOOK_URL", ""), Path(args.out) if args.out else None, args.force)
    except (AlertError, ValueError, requests.RequestException) as e:
        print(f"ERROR: {redact_secrets(str(e))}", file=sys.stderr)
        return 1
    log.info("%s", done)
    return 0


if __name__ == "__main__":
    sys.exit(main())
