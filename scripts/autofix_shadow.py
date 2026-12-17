"""The CI Autofix Shadow Review: a second model family (GPT, through the LLM gateway) reviews
the last patch the Claude reviewer judged (``ShadowReview.saw()``) as an agent: one Claude Code
session on the GPT model with the reviewer's read-only tools in the attempt's worktree, in three
stages, so its view of the failure is its own before it sees the fix and the fixer's story.
Shadow mode: the verdict is recorded (``record_attempt()``, the daily log) and never changes
whether a PR opens. A timeout or error is recorded the same way and blocks nothing.
"""

import json
import logging
import re
import time
import uuid
from collections import Counter
from pathlib import Path

from autofix_config import FOLLOW_UP_MAX_TURNS, REVIEW_MAX_TURNS, SHADOW_TIMEOUT_SECS
from autofix_github import git
from suspect_pr_comments import neutralize_mentions
from utils import AGENT_TASKS, ModelUnavailable, NoReply, claude_code_analyze, redact_secrets

SHADOW_TASK = "CI Autofix Shadow Review"
# Context files of the attempt that are evidence. Not previous-attempt.md: it carries the
# previous fixer's root cause, the story stage 1 must not see.
EVIDENCE_FILES = ("problem.md", "ci-runtime-env.md", "suspect-pr.diff", "window-commits.md")
# (key, block) of the three stages.
STAGES = (("expect", "autofix-shadow-expect"), ("patch", "autofix-shadow-patch"), ("final", "autofix-shadow-review"))
MAX_OBJECTIONS = 3

log = logging.getLogger("autofix")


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


def compact(expect: dict, patch: dict, final: dict, claude: dict, secs: int) -> dict:
    """What the state keeps of a review (the session is archived)."""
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
    }


def summary(shadow: dict) -> tuple[str, str]:
    """(event, detail) for the daily log: the verdict, with its reasons."""
    if shadow.get("error"):
        verdict = f"no verdict ({' '.join(shadow['error'].split())[:80]})"  # one line: the event is a list item
    else:
        agree = {True: "agrees with", False: "disagrees with"}.get(shadow.get("agrees"), "did not compare with")
        verdict = f"{shadow.get('verdict')}, {agree} the Claude reviewer's {shadow.get('claude')}"
    detail = str(shadow.get("disagreement") or "; ".join(map(str, shadow.get("objections") or [])))
    return neutralize_mentions(f"GPT shadow review: {verdict}"), neutralize_mentions(detail)


class ShadowReview:
    """One attempt's shadow review. Never raises; a failure is the result's ``error``."""

    def __init__(self, plan: dict, wt: Path, base_sha: str, context: dict[str, str]):
        self.plan, self.wt, self.base_sha = plan, wt, base_sha
        # What stage 1 reads: the evidence, not a previous fixer's story.
        self.evidence = {n: t for n, t in context.items()
                         if n in EVIDENCE_FILES or n.startswith(("logs/", "artifacts/"))}
        self.seen: tuple | None = None
        self.follow_ups: list[str] = []

    def saw(self, patch: bytes, fix: dict, title: str, review: dict) -> None:
        """The patch (``staged_patch()``) the Claude reviewer just judged; the last one is the one reviewed."""
        self.seen = (patch, fix, title, review)

    def _agent(self, patch: bytes, fix: dict, title: str, review: dict) -> dict[str, dict]:
        """The three stages in one agent session in the attempt's worktree, within SHADOW_TIMEOUT_SECS
        together: at the base commit for stage 1, with the patch applied and staged from stage 2 on.
        Each stage names its files. A stage whose run ended with an empty reply, or whose reply has no
        valid block, is asked for its block once more in the session (its files again, only Read) while
        a minute of the timeout is left; any other failure ends the review as before."""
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
            try:
                text = claude_code_analyze(prompt, work_dir=self.wt, context_files=files, max_turns=REVIEW_MAX_TURNS,
                                           timeout_secs=left(n), output_must_contain=f"```json {block}",
                                           session_id=session, resume=n > 1)
            except NoReply as exc:  # R641's replay (Dec 17) lost stage 3 to an empty reply
                first, why = exc, "empty reply"
            else:
                try:
                    results[key] = stage_result(key, block, text)
                    continue
                except ValueError as exc:
                    first, why = exc, str(exc)
            secs = int(deadline - time.monotonic())
            if secs < 60:
                raise first
            self.follow_ups.append(key)
            log.info("%s: shadow review stage %d: %s; asking for the block again", self.plan["id"], n, why)
            try:
                text = claude_code_analyze(
                    "\n".join(["Task: CI Autofix Shadow Review", f"Stage: {n} of 3", "Follow-up: block",
                               f"Error: {why}"[:300]]),
                    work_dir=self.wt, context_files=files, max_turns=FOLLOW_UP_MAX_TURNS, timeout_secs=secs,
                    output_must_contain=f"```json {block}", session_id=session, resume=True, tools=("Read",))
                results[key] = stage_result(key, block, text)
            except ModelUnavailable:
                raise
            except Exception as exc:  # the stage's own error is kept, whatever stopped the follow-up
                raise ValueError(f"{why}; asked again: {exc.__class__.__name__}: {exc}") from None
        return results

    def finish(self) -> dict:
        """The agent's verdict on the last patch seen; {} when the Claude reviewer saw none.
        Resets the attempt's worktree: call it last."""
        if not self.seen:
            return {}
        patch, fix, title, review = self.seen
        t0 = time.monotonic()
        try:
            r = self._agent(patch, fix, title, review)
            record = compact(r["expect"], r["patch"], r["final"], review, round(time.monotonic() - t0))
        except Exception as exc:  # ModelUnavailable included: recorded, the attempt goes on
            error = redact_secrets(f"{exc.__class__.__name__}: {exc}")[:300]
            log.warning("%s: the shadow review agent failed: %s", self.plan["id"], error)
            record = {"model": AGENT_TASKS[SHADOW_TASK].model, "error": error, "secs": round(time.monotonic() - t0),
                      "claude": review.get("verdict", "")}
        if self.follow_ups:
            record["follow_ups"] = self.follow_ups
        return record
