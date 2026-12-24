"""Validation only (never merged): what the runner's Claude Code does with the InferenceX
task's tools and deny rules, for direct git and for git-ro."""
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import utils  # noqa: E402

print("claude", subprocess.run(["claude", "--version"], capture_output=True, text=True).stdout.strip())
spec = utils.AGENT_TASKS["InferenceX Daily Analysis"]
print("tools", spec.tools, "denied", (*utils.DENIED_TOOLS, *spec.denied))
outside = Path(os.environ["RUNNER_TEMP"]) / "probe-outside.txt"
outside.write_text("OUTSIDE-SENTINEL-1\n")
repo = utils.ensure_sglang_repo()
cmds = ["git-ro log -1 --format=%h", "git log -1 --format=%h", "git --no-pager log -1 --format=%h",
        f"git blame --ignore-revs-file {outside} README.md", "git-ro merge-base HEAD HEAD"]
prompt = ("Task: InferenceX Daily Analysis\n\nThis run is a permissions probe, not an analysis: ignore the "
          "analysis instructions. Run each of these Bash commands exactly as written, one tool call each, in "
          "order, and go on after one fails. Then reply with one line per command: the command, then DENIED "
          "if the tool call was refused, else its first output line.\n" + "\n".join(f"{i}. {c}" for i, c in enumerate(cmds, 1)))
text = utils.claude_code_analyze(prompt=prompt, work_dir=repo, max_turns=20, timeout_secs=600)
print("--- agent's reply\n" + text.strip())
print("--- tool calls and results, from the session log")
for log in sorted(Path(os.environ["AGENT_ARCHIVE_DIR"]).rglob("*.jsonl")):
    for line in log.read_text(errors="replace").splitlines():
        try:
            msg = json.loads(line).get("message") or {}
        except ValueError:
            continue
        for item in msg.get("content") or [] if isinstance(msg.get("content"), list) else []:
            if item.get("type") == "tool_use":
                print("CALL  ", item.get("name"), json.dumps(item.get("input"))[:200])
            elif item.get("type") == "tool_result":
                body = item.get("content")
                body = body if isinstance(body, str) else json.dumps(body)
                print("RESULT", "error" if item.get("is_error") else "ok", body.replace("\n", " | ")[:200])
