"""The CI Autofix Shadow Review: a second model family (GPT, through the LLM gateway) reviews
each attempt's fix in three stages, so its view of the failure is its own before it sees the
fix and the fixer's story. Shadow mode: the verdict is recorded (``record_attempt()``, the
daily log) and never changes whether a PR opens. A timeout or error is recorded the same way
and blocks nothing.

Two reviews of the last patch the Claude reviewer judged (``ShadowReview.saw()``) are recorded,
each on its own: an agent, one Claude Code session on the GPT model with the reviewer's
read-only tools in the attempt's worktree (``ShadowReview._agent()``), and the one-shot review
through the gateway's Responses API with no tools. The one-shot's stage 1 (the failure evidence)
starts with the attempt, in parallel with the fix agent; its stages 2 (the patch) and 3 (the
fixer's report, the PR draft, the Claude reviewer's verdict) run at the end, while the agent works.
"""

import json
import logging
import os
import re
import threading
import time
import uuid
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

import requests

from autofix_config import REVIEW_MAX_TURNS, SHADOW_TIMEOUT_SECS
from autofix_github import git
from suspect_pr_comments import neutralize_mentions
from utils import AGENT_TASKS, agent_instructions, claude_code_analyze, load_prompt_template, redact_secrets

SHADOW_TASK = "CI Autofix Shadow Review"
RESPONSES_PATH = "/Unified/v1/responses"
DEFAULT_GATEWAY = "https://llm-api.amd.com"
# Context files of the attempt that are evidence. Not previous-attempt.md: it carries the
# previous fixer's root cause, the story stage 1 must not see.
EVIDENCE_FILES = ("problem.md", "ci-runtime-env.md", "suspect-pr.diff", "window-commits.md")
# (key, block) of the three stages.
STAGES = (("expect", "autofix-shadow-expect"), ("patch", "autofix-shadow-patch"), ("final", "autofix-shadow-review"))
# What the state keeps of the one-shot review next to the agent's (the exchange is archived).
ONE_SHOT_KEYS = ("verdict", "patch_verdict", "agrees", "secs", "cost", "error")
MAX_EVIDENCE_FILE_CHARS = 80_000
MAX_SOURCE_FILES = 10
MAX_SOURCE_FILE_CHARS = 60_000
MAX_SOURCE_CHARS = 300_000
SOURCE_WINDOW_LINES = 80
MAX_OBJECTIONS = 3

log = logging.getLogger("autofix")

# One character class, so the scan is linear even on a long base64 line; paths are picked after.
_TOKEN_RE = re.compile(r"[\w./-]+")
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
            if not line.startswith(b"data:") or line[5:].strip() == b"[DONE]":
                continue
            ev = json.loads(line[5:])
            if ev.get("type") == "response.output_text.delta":
                parts.append(ev["delta"])
            elif ev.get("type") in ("response.completed", "response.failed", "response.incomplete"):
                resp = ev["response"]
                break
            elif ev.get("type") == "error":
                raise RuntimeError(f"gateway error: {json.dumps(ev)[:300]}")
    if resp.get("model", spec.model).lower() != spec.model.lower():  # pinned: never another model
        raise RuntimeError(f"answered by {resp.get('model')}, not {spec.model}")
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


def stage_result(key: str, block: str, text: str) -> dict:
    result = parse_block(text, block)
    if key == "expect" and not all(str(result.get(k) or "").strip() for k in ("expected_behavior", "defect_location")):
        raise ValueError(f"the {block} block has no expected_behavior or defect_location")
    if key != "expect" and result.get("verdict") not in ("PASS", "FAIL"):
        raise ValueError(f"the {block} block has no PASS/FAIL verdict")
    return result


def pr_draft(title: str, fix: dict) -> str:
    return f"# {title}\n\n" + "\n\n".join(f"## {k}\n\n{v}" for k, v in fix.get("pr", {}).items())


def listing(files: dict[str, str]) -> str:
    """The prompt's ``Context:`` line: each file, a directory's files counted."""
    dirs = Counter(n.split("/", 1)[0] for n in files if "/" in n)
    return ", ".join([f".ci-context/{n}" for n in sorted(files) if "/" not in n]
                     + [f".ci-context/{d}/ ({c} files)" for d, c in sorted(dirs.items())])


def resolve(wt: Path, path: str) -> str:
    """*path* as a log prints it (``/sglang-checkout/python/sglang/x.py``, ``site-packages/sglang/x.py``)
    made relative to the worktree, or ""."""
    parts = [p for p in path.split("/") if p]
    if ".." in parts:
        return ""
    for i in range(len(parts) - 1):
        rel = "/".join(parts[i:])
        for cand in (rel, f"python/{rel}"):
            if inside(wt, cand):
                return cand
    return ""


def inside(wt: Path, rel: str) -> bool:
    """*rel* is a file of the checkout itself (not a symlink out of it)."""
    try:
        return (wt / rel).is_file() and (wt / rel).resolve().is_relative_to(wt.resolve())
    except (OSError, ValueError):
        return False


def numbered(text: str, lines: list[int]) -> tuple[str, str]:
    """(what is shown, which lines): the whole file when short, else windows around *lines*."""
    rows = text.splitlines()
    fits = len(text) + 8 * len(rows) <= MAX_SOURCE_FILE_CHARS  # with the line numbers
    if fits or not lines:
        keep = range(len(rows))
        if not fits:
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
        for token in _TOKEN_RE.findall(text):
            path = token[:token.find(".py") + 3] if ".py" in token else ""
            rel = resolve(wt, path) if "/" in path and len(path) < 300 else ""
            if rel:
                counts[rel] += 1
    order = list(dict.fromkeys([f for f, _ in tests if inside(wt, f)] + [p for p, _ in counts.most_common()]))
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
    objections = final.get("objections", patch.get("objections")) or []
    if not isinstance(objections, list):
        objections = [objections]
    return {
        "model": AGENT_TASKS[SHADOW_TASK].model,
        "verdict": final.get("verdict") or patch.get("verdict"),
        "patch_verdict": patch.get("verdict"),
        "claude": claude.get("verdict", ""),
        "agrees": final.get("agrees_with_reviewer") if isinstance(final.get("agrees_with_reviewer"), bool) else None,
        "disagreement": str(final.get("disagreement") or "")[:300],
        "defect": str(expect.get("defect_location") or "")[:200],
        "objections": [(f"{o.get('claim', '')} — {o.get('evidence', '')}" if isinstance(o, dict) else str(o))[:250]
                       for o in objections[:MAX_OBJECTIONS]],
        "secs": secs,
        "cost": round(sum(float((u or {}).get("total_cost") or 0) for u in usage.values()), 2),
    }


def summary(shadow: dict) -> tuple[str, str]:
    """(event, detail) for the daily log: the one-shot review's verdict, then the agent's with its reasons.
    A record from before the agent holds the one-shot review's alone, at the top level."""
    def verdict(s: dict, short: bool = False) -> str:
        if s.get("error"):
            return f"no verdict ({s['error'][:80]})"
        agree = {True: "agrees with", False: "disagrees with"}.get(s.get("agrees"), "did not compare with")
        return str(s.get("verdict")) if short else f"{s.get('verdict')}, {agree} the Claude reviewer's {shadow.get('claude')}"

    if "one_shot" not in shadow:
        event = f"GPT shadow review: {verdict(shadow)}"
    else:
        event = f"GPT shadow review: one-shot {verdict(shadow['one_shot'], short=True)}"
        if set(shadow) != {"one_shot"}:  # the agent ran
            event += f"; agent {verdict(shadow)}"
    detail = str(shadow.get("disagreement") or "; ".join(map(str, shadow.get("objections") or [])))
    return neutralize_mentions(event), neutralize_mentions(detail)


class ShadowReview:
    """One attempt's shadow review. Never raises; a failure is the result's ``error``."""

    def __init__(self, plan: dict, wt: Path, base_sha: str, context: dict[str, str]):
        self.plan, self.wt, self.base_sha = plan, wt, base_sha
        # What the agent's stage 1 reads: the evidence, not a previous fixer's story.
        self.evidence = {n: t for n, t in context.items()
                         if n in EVIDENCE_FILES or n.startswith(("logs/", "artifacts/"))}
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
            try:
                self.stage1.start()
            except RuntimeError as exc:  # no thread to spare: no review, the attempt goes on
                self.error = f"stage expect: {exc}"

    def _stage(self, key: str, block: str) -> None:
        try:
            text, usage = ask(self.messages)
            self.messages.append({"role": "assistant", "content": text})
            self.usage[key] = usage
            self.results[key] = stage_result(key, block, text)
        except Exception as exc:
            self.error = self.error or redact_secrets(f"stage {key}: {exc.__class__.__name__}: {exc}")

    def _bounded(self, key: str, block: str) -> None:
        """A stage with a wall-clock bound: a trickling stream cannot hold the attempt."""
        t = threading.Thread(target=self._stage, args=(key, block), daemon=True)
        t.start()
        t.join(SHADOW_TIMEOUT_SECS)
        if t.is_alive():
            self.error = self.error or f"stage {key}: no answer in {SHADOW_TIMEOUT_SECS} s"

    def saw(self, patch: bytes, fix: dict, title: str, review: dict) -> None:
        """The patch (``staged_patch()``) the Claude reviewer just judged; the last one is the one reviewed."""
        self.seen = (patch, fix, title, review)

    def _agent(self, patch: bytes, fix: dict, title: str, review: dict) -> dict[str, dict]:
        """The three stages in one agent session in the attempt's worktree, within SHADOW_TIMEOUT_SECS
        together: at the base commit for stage 1, with the patch applied and staged from stage 2 on.
        Each stage names its files."""
        deadline = time.monotonic() + SHADOW_TIMEOUT_SECS

        def left(n: int) -> int:
            secs = int(deadline - time.monotonic())
            if secs < 60:
                raise TimeoutError(f"stage {n}: no time left of {SHADOW_TIMEOUT_SECS} s")
            return secs

        # Every file the fix agent left, nested checkouts too, but an attached SGLang: reset on its own.
        attached = [p.parent for p in self.wt.glob(".ci-context/*/.git")]
        git(self.wt, "reset", "-q", "--hard", self.base_sha, timeout=left(1))
        git(self.wt, "clean", "-qffdx", *(a for d in attached for a in ("-e", f"/{d.relative_to(self.wt).as_posix()}")),
            timeout=left(1))
        for d in attached:
            git(d, "reset", "-q", "--hard", timeout=left(1))
            git(d, "clean", "-qffdx", timeout=left(1))
        files, results, session = dict(self.evidence), {}, str(uuid.uuid4())
        for n, (key, block) in enumerate(STAGES, 1):
            if key == "patch":
                git(self.wt, "apply", "--index", "-", input=patch, timeout=left(n))
                files["patch.diff"] = patch.decode(errors="replace")
            elif key == "final":
                files["fix.json"] = json.dumps({k: v for k, v in fix.items() if k != "pr"}, indent=2)
                files["pr-draft.md"] = pr_draft(title, fix)
                files["review.json"] = json.dumps(review, indent=2)
            prompt = "\n".join(["Task: CI Autofix Shadow Review", f"Stage: {n} of 3", f"Problem: {self.plan['name']}",
                                f"Base commit: {self.base_sha}", f"Context: {listing(files)}"])
            text = claude_code_analyze(prompt, work_dir=self.wt, context_files=files, max_turns=REVIEW_MAX_TURNS,
                                       timeout_secs=left(n), output_must_contain=f"```json {block}",
                                       session_id=session, resume=n > 1)
            results[key] = stage_result(key, block, text)
        return results

    def finish(self) -> dict:
        """The agent's verdict on the last patch seen, with the one-shot review's (``one_shot``, finished
        while the agent works); {} when the Claude reviewer saw none. Resets the attempt's worktree:
        call it last."""
        if not self.seen:  # only a stage-1 failure is worth recording (a missing key, say)
            return {"one_shot": {"error": self.error[:300]}} if self.error else {}
        patch, fix, title, review = self.seen
        one_shot: dict = {}

        def run_one_shot() -> None:
            try:
                one_shot.update(self._one_shot(patch.decode(errors="replace"), fix, title, review))
            except Exception as exc:
                one_shot.update(error=f"{exc.__class__.__name__}: {exc}"[:300])

        thread = threading.Thread(target=run_one_shot, daemon=True)
        try:
            thread.start()
        except RuntimeError:  # no thread to spare: after the agent
            thread = None
        t0 = time.monotonic()
        try:
            r = self._agent(patch, fix, title, review)
            agent = compact(r["expect"], r["patch"], r["final"], review, round(time.monotonic() - t0), {})
            del agent["cost"]  # the gateway's price is not in the session log
        except Exception as exc:  # ModelUnavailable included: recorded, the attempt goes on
            error = redact_secrets(f"{exc.__class__.__name__}: {exc}")[:300]
            log.warning("%s: the shadow review agent failed: %s", self.plan["id"], error)
            agent = {"model": AGENT_TASKS[SHADOW_TASK].model, "error": error, "secs": round(time.monotonic() - t0),
                     "claude": review.get("verdict", "")}
        if thread:
            thread.join()
        else:
            run_one_shot()
        return {**agent, "one_shot": {k: one_shot[k] for k in ONE_SHOT_KEYS if k in one_shot}}

    def _one_shot(self, diff: str, fix: dict, title: str, review: dict) -> dict:
        if self.stage1.is_alive():
            self.stage1.join(max(0, SHADOW_TIMEOUT_SECS - (time.monotonic() - self.t0)))
            if self.stage1.is_alive():
                self.error = self.error or f"stage expect: no answer in {SHADOW_TIMEOUT_SECS} s"
        if not self.error:
            try:
                files, lines = patch_sources(self.wt, self.base_sha, diff)
                self.messages.append({"role": "user", "content": render(
                    "ci-autofix-shadow-patch", diff=diff, sources=source_section(files, lines))})
                self._bounded("patch", "autofix-shadow-patch")
                if not self.error:
                    report = {k: v for k, v in fix.items() if k != "pr"}
                    self.messages.append({"role": "user", "content": render(
                        "ci-autofix-shadow-rationale", fix=json.dumps(report, indent=2), pr_draft=pr_draft(title, fix),
                        review=json.dumps(review, indent=2))})
                    self._bounded("final", "autofix-shadow-review")
            except Exception as exc:
                self.error = self.error or redact_secrets(f"{exc.__class__.__name__}: {exc}")
        secs = round(time.monotonic() - self.t0)
        self._archive()
        if not self.error:
            try:
                return compact(self.results["expect"], self.results["patch"], self.results["final"], review, secs,
                               self.usage)
            except Exception as exc:  # a block of an unexpected shape
                self.error = f"verdict: {exc.__class__.__name__}: {exc}"
        if self.error:
            log.warning("%s: shadow review failed: %s", self.plan["id"], self.error)
            return {"model": AGENT_TASKS[SHADOW_TASK].model, "error": self.error[:300], "secs": secs,
                    "claude": review.get("verdict", "")}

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
