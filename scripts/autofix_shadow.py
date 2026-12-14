"""The CI Autofix Shadow Review: a second model family (GPT, through the LLM gateway's
Responses API) reviews each attempt's fix in three stages, so its view of the failure is
its own before it sees the fix and the fixer's story. Shadow mode: the verdict is
recorded (``record_attempt()``, the daily log) and never changes whether a PR opens.
A timeout or error is recorded the same way and blocks nothing.

Stage 1 (the failure evidence) starts with the attempt, in parallel with the fix agent;
stages 2 (the patch) and 3 (the fixer's report, the PR draft, the Claude reviewer's
verdict) run on the last patch the Claude reviewer judged (``ShadowReview.attach()``).
"""

import json
import logging
import os
import re
import threading
import time
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

import requests

from autofix_config import SHADOW_TIMEOUT_SECS
from autofix_github import git
from utils import AGENT_TASKS, agent_instructions, load_prompt_template, redact_secrets

SHADOW_TASK = "CI Autofix Shadow Review"
RESPONSES_PATH = "/Unified/v1/responses"
DEFAULT_GATEWAY = "https://llm-api.amd.com"
# Context files of the attempt that are evidence. Not previous-attempt.md: it carries the
# previous fixer's root cause, the story stage 1 must not see.
EVIDENCE_FILES = ("problem.md", "ci-runtime-env.md", "suspect-pr.diff", "window-commits.md")
MAX_EVIDENCE_FILE_CHARS = 80_000
MAX_SOURCE_FILES = 10
MAX_SOURCE_FILE_CHARS = 60_000
MAX_SOURCE_CHARS = 300_000
SOURCE_WINDOW_LINES = 80
MAX_OBJECTIONS = 3

log = logging.getLogger("autofix")

_PY_PATH_RE = re.compile(r"[\w./-]*[\w-]+/[\w./-]*\.py\b")
_FRAME_RE = re.compile(r'File "([^"]+\.py)", line (\d+)')
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? ", re.MULTILINE)
_DIFF_FILE_RE = re.compile(r"^diff --git a/(\S+) b/", re.MULTILINE)


def gateway() -> tuple[str, str]:
    """(Responses URL, key). The key is ``LLM_GATEWAY_KEY``, else the one in Claude Code's
    ``ANTHROPIC_CUSTOM_HEADERS``; the host is the one Claude Code reaches."""
    key = os.environ.get("LLM_GATEWAY_KEY", "")
    if not key:
        m = re.search(r"Ocp-Apim-Subscription-Key:\s*(\S+)", os.environ.get("ANTHROPIC_CUSTOM_HEADERS", ""))
        key = m.group(1) if m else ""
    base = os.environ.get("LLM_GATEWAY_URL") or os.environ.get("ANTHROPIC_BASE_URL") or DEFAULT_GATEWAY
    parts = urlsplit(base)
    return f"{parts.scheme}://{parts.netloc}{RESPONSES_PATH}", key


def ask(messages: list[dict], timeout: int = SHADOW_TIMEOUT_SECS) -> tuple[str, dict]:
    """One Responses call (streamed: the gateway rejects background mode); (text, usage)."""
    url, key = gateway()
    if not key:
        raise RuntimeError("no LLM gateway key")
    spec = AGENT_TASKS[SHADOW_TASK]
    body = {"model": spec.model, "instructions": agent_instructions(SHADOW_TASK), "input": messages,
            "stream": True, "reasoning": {"effort": spec.effort}}
    deadline = time.monotonic() + timeout
    parts, resp = [], {}
    with requests.post(url, json=body, headers={"Ocp-Apim-Subscription-Key": key}, stream=True,
                       timeout=(30, timeout)) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if time.monotonic() > deadline:
                raise TimeoutError(f"no answer in {timeout} s")
            if not line.startswith(b"data:"):
                continue
            ev = json.loads(line[5:])
            if ev.get("type") == "response.output_text.delta":
                parts.append(ev["delta"])
            elif ev.get("type") in ("response.completed", "response.failed", "response.incomplete"):
                resp = ev["response"]
            elif ev.get("type") == "error":
                raise RuntimeError(f"gateway error: {json.dumps(ev)[:300]}")
    if resp.get("status") != "completed":
        raise RuntimeError(f"response {resp.get('status')}: "
                           f"{json.dumps(resp.get('error') or resp.get('incomplete_details'))[:300]}")
    return "".join(parts), resp.get("usage") or {}


def parse_block(text: str, name: str) -> dict:
    m = list(re.finditer(rf"^```json[ \t]+{name}[ \t]*\n(.*?)^```", text or "", re.DOTALL | re.MULTILINE))
    if not m:
        raise ValueError(f"no ```json {name}``` block")
    data = json.loads(m[-1].group(1))
    if not isinstance(data, dict):
        raise ValueError(f"the {name} block is not an object")
    return data


def resolve(wt: Path, path: str) -> str:
    """*path* as a log prints it (``/sglang-checkout/python/sglang/x.py``, ``site-packages/sglang/x.py``)
    made relative to the worktree, or ""."""
    parts = path.strip("/").split("/")
    for i in range(len(parts) - 1):
        rel = "/".join(parts[i:])
        for cand in (rel, f"python/{rel}"):
            if (wt / cand).is_file():
                return cand
    return ""


def numbered(text: str, lines: list[int]) -> tuple[str, str]:
    """(what is shown, which lines): the whole file when short, else windows around *lines*."""
    rows = text.splitlines()
    if len(text) <= MAX_SOURCE_FILE_CHARS or not lines:
        keep = range(len(rows))
        if len(text) > MAX_SOURCE_FILE_CHARS:
            keep = range(min(len(rows), MAX_SOURCE_FILE_CHARS // 80))
    else:
        keep = sorted({i for n in lines for i in range(max(0, n - 1 - SOURCE_WINDOW_LINES),
                                                       min(len(rows), n + SOURCE_WINDOW_LINES))})
    out, prev = [], -2
    for i in keep:
        if i != prev + 1:
            out.append("   ...")
        out.append(f"{i + 1:5}| {rows[i]}")
        prev = i
    shown = "whole file" if len(keep) == len(rows) else f"parts of {len(rows)} lines"
    return "\n".join(out)[:MAX_SOURCE_FILE_CHARS], shown


def source_section(files: dict[str, str], lines: dict[str, list[int]]) -> str:
    out, total = [], 0
    for path, text in files.items():
        body, shown = numbered(text, lines.get(path) or [])
        if total + len(body) > MAX_SOURCE_CHARS:
            out.append(f"(left out for size: {path})")
            continue
        total += len(body)
        out.append(f"===== {path} ({shown}) =====\n{body}")
    return "\n\n".join(out) or "(none)"


def evidence_sources(wt: Path, tests: list, texts: list[str]) -> tuple[dict[str, str], dict[str, list[int]]]:
    """The failing test files and the repo files the logs name most (traceback frames count
    with their line numbers), read from *wt* before the fix agent edits it."""
    counts, lines = Counter(), {}
    for text in texts:
        for path, n in _FRAME_RE.findall(text):
            rel = resolve(wt, path)
            if rel:
                counts[rel] += 1
                lines.setdefault(rel, []).append(int(n))
        for path in _PY_PATH_RE.findall(text):
            rel = resolve(wt, path)
            if rel:
                counts[rel] += 1
    order = list(dict.fromkeys([f for f, _ in tests if (wt / f).is_file()] + [p for p, _ in counts.most_common()]))
    files = {p: (wt / p).read_text(errors="replace") for p in order[:MAX_SOURCE_FILES]}
    return files, lines


def patch_sources(wt: Path, base_sha: str, diff: str) -> tuple[dict[str, str], dict[str, list[int]]]:
    """The files the patch changes, as they were at *base_sha*, with the hunks' lines."""
    files, lines = {}, {}
    chunks = re.split(r"(?=^diff --git )", diff, flags=re.MULTILINE)
    for chunk in chunks:
        m = _DIFF_FILE_RE.match(chunk)
        if not m or len(files) >= MAX_SOURCE_FILES:
            continue
        text = git(wt, "show", f"{base_sha}:{m.group(1)}", check=False)
        if text:
            files[m.group(1)] = text
            lines[m.group(1)] = [int(a) + int(b or 1) // 2 for a, b in _HUNK_RE.findall(chunk)]
    return files, lines


def evidence_text(context: dict[str, str]) -> str:
    names = [n for n in EVIDENCE_FILES if n in context] + sorted(n for n in context if n.startswith("logs/"))
    return "\n\n".join(f"===== .ci-context/{n} =====\n{context[n][-MAX_EVIDENCE_FILE_CHARS:]}" for n in names)


def render(template: str, **values: str) -> str:
    text = load_prompt_template(template)
    if not text:
        raise RuntimeError(f"agent/api-prompts.md has no {template}")
    return text.format(**values)


def compact(expect: dict, patch: dict, final: dict, claude: dict, secs: int, usage: dict) -> dict:
    """What the state keeps of a review (the full exchange is archived)."""
    objections = final.get("objections") or patch.get("objections") or []
    return {
        "model": AGENT_TASKS[SHADOW_TASK].model,
        "verdict": final.get("verdict") or patch.get("verdict"),
        "patch_verdict": patch.get("verdict"),
        "claude": claude.get("verdict", ""),
        "agrees": final.get("agrees_with_reviewer"),
        "disagreement": str(final.get("disagreement") or "")[:300],
        "defect": str(expect.get("defect_location") or "")[:200],
        "objections": [(f"{o.get('claim', '')} — {o.get('evidence', '')}" if isinstance(o, dict) else str(o))[:250]
                       for o in objections[:MAX_OBJECTIONS]],
        "secs": secs,
        "cost": round(sum(float(u.get("total_cost") or 0) for u in usage.values()), 2),
    }


def summary(shadow: dict) -> tuple[str, str]:
    """(event, detail) for the daily log."""
    if shadow.get("error"):
        return f"GPT shadow review: no verdict ({shadow['error'][:80]})", ""
    agree = {True: "agrees with", False: "disagrees with"}.get(shadow.get("agrees"), "did not compare with")
    event = f"GPT shadow review: {shadow.get('verdict')}, {agree} the Claude reviewer's {shadow.get('claude')}"
    return event, shadow.get("disagreement") or "; ".join(shadow.get("objections") or [])


class ShadowReview:
    """One attempt's shadow review. Never raises; a failure is the result's ``error``."""

    def __init__(self, plan: dict, wt: Path, base_sha: str, context: dict[str, str]):
        self.plan, self.wt, self.base_sha = plan, wt, base_sha
        self.t0 = time.monotonic()
        self.seen: tuple | None = None
        self.messages: list[dict] = []
        self.usage: dict[str, dict] = {}
        self.error = ""
        try:
            files, lines = evidence_sources(wt, plan["tests"],
                                            [v for k, v in context.items() if k.startswith("logs/")])
            self.messages.append({"role": "user", "content": render(
                "ci-autofix-shadow-evidence", problem=plan["name"], base=base_sha,
                evidence=evidence_text(context), sources=source_section(files, lines))})
        except Exception as exc:
            self.error = f"{exc.__class__.__name__}: {exc}"
        self.stage1 = threading.Thread(target=self._stage, args=("expect", "autofix-shadow-expect"), daemon=True)
        self.results: dict[str, dict] = {}
        if not self.error:
            self.stage1.start()

    def _stage(self, key: str, block: str) -> None:
        try:
            text, usage = ask(self.messages)
            self.messages.append({"role": "assistant", "content": text})
            self.usage[key] = usage
            self.results[key] = parse_block(text, block)
        except Exception as exc:
            self.error = self.error or f"stage {key}: {exc.__class__.__name__}: {exc}"

    def saw(self, diff: str, fix: dict, title: str, review: dict) -> None:
        """The patch the Claude reviewer just judged; the last one is the one reviewed."""
        self.seen = (diff, fix, title, review)

    def finish(self) -> dict:
        """Stages 2 and 3 on the last patch seen; {} when the Claude reviewer saw none."""
        if not self.seen:
            return {}
        diff, fix, title, review = self.seen
        if self.stage1.is_alive():
            self.stage1.join(max(0, SHADOW_TIMEOUT_SECS - (time.monotonic() - self.t0)))
            if self.stage1.is_alive():
                self.error = self.error or f"stage expect: no answer in {SHADOW_TIMEOUT_SECS} s"
        if not self.error:
            try:
                files, lines = patch_sources(self.wt, self.base_sha, diff)
                self.messages.append({"role": "user", "content": render(
                    "ci-autofix-shadow-patch", diff=diff, sources=source_section(files, lines))})
                self._stage("patch", "autofix-shadow-patch")
                if not self.error:
                    draft = f"# {title}\n\n" + "\n\n".join(f"## {k}\n\n{v}" for k, v in fix.get("pr", {}).items())
                    report = {k: v for k, v in fix.items() if k != "pr"}
                    self.messages.append({"role": "user", "content": render(
                        "ci-autofix-shadow-rationale", fix=json.dumps(report, indent=2), pr_draft=draft,
                        review=json.dumps(review, indent=2))})
                    self._stage("final", "autofix-shadow-review")
            except Exception as exc:
                self.error = self.error or f"{exc.__class__.__name__}: {exc}"
        secs = round(time.monotonic() - self.t0)
        self._archive()
        if self.error:
            log.warning("%s: shadow review failed: %s", self.plan["id"], self.error)
            return {"model": AGENT_TASKS[SHADOW_TASK].model, "error": self.error[:300], "secs": secs,
                    "claude": review.get("verdict", "")}
        return compact(self.results["expect"], self.results["patch"], self.results["final"], review, secs,
                       self.usage)

    def _archive(self) -> None:
        root = os.environ.get("AGENT_ARCHIVE_DIR")
        if not root:
            return
        try:
            dest = Path(root) / f"{time.strftime('%Y%m%d-%H%M%S')}-{os.urandom(3).hex()}-CI_Autofix_Shadow_Review"
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "conversation.json").write_text(redact_secrets(json.dumps(
                {"problem": self.plan["id"], "messages": self.messages, "usage": self.usage, "error": self.error},
                indent=2)))
        except Exception as exc:
            log.warning("Could not archive the shadow review: %s", exc)
