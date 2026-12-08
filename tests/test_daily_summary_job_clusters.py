import json
import re
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import daily_cross_workflow_summary as summary  # noqa: E402


RUN = "https://github.com/sgl-project/sglang/actions/runs/39150288819"


def _job(job_id: int, name: str = "job", cluster: str = "") -> dict:
    analysis = "### Commit Info\nsha\n"
    if cluster:
        analysis += f"\n### Failure Cluster\n{cluster}\n\n### Facts\n- x\n"
    return {
        "run_url": RUN,
        "job_name": name,
        "job_id": job_id,
        "started_at": "2026-10-19T17:40:00Z",
        "failed_steps": ["pytest"],
        "analysis": analysis,
    }


def _link(job_id: int, label: str = "leg") -> str:
    return f"[{label}]({RUN}/job/{job_id})"


# Shapes taken from the Oct 15-19 reports that the dashboard could not join.
REPORT = f"""# Daily Cross-Workflow Summary — 2026-10-19

## TL;DR
🟡 YELLOW · run labels: N18 = {_link(9)}

## Failure clusters (deduplicated across all workflows)

### R268 · 🆕 · Diffusion unit test needs Python 3.11 — 1 leg

| Workflow | Job (shard) | Test File | Test Function | Error | Log |
|---|---|---|---|---|---|
| pr-test-amd | {_link(1)} | `test_a.py` | `test_x` | AttributeError | [log]({RUN}/job/1) |

### R239–R241 · DSV4 HIP unit tests broken — day 2

| Job (shard) | Test File | Test Function | Error |
|---|---|---|---|
| {_link(2)} | `test_dsv4.py` | `test_y` | abort |

### R264 · R265 · 🆕 · miles MI35x nightly

| ID | Job | Test File | Error | Log |
|---|---|---|---|---|
| R264 | {_link(3)} | `test_m.py` | OOM | |
| R265 | {_link(4)} | `test_n.py` | hang | |

<details><summary><b>Known stable clusters (no new action today)</b> · click to expand</summary>

| ID | Cluster · test file::function · legs | Workflows × legs | First seen / status | In-flight fix |
|---|---|---|---|---|
| R25 | Grok TypeError · `test_grok.py` · N18 {_link(5, "720")} {_link(6, "724")} | nightly ×2 | Sep 4 | ❌ |
| R110 | DeepSeek-R1 server never comes up · {_link(7)} | pr-test ×1 | Oct 2 | ❌ |

</details>

## How this report is generated
- Only completed runs counted.
"""


class SplitJobClusterBlockTests(unittest.TestCase):
    def test_block_is_stripped_and_inverted(self):
        text = (
            REPORT
            + '\n```json job-clusters\n{"R25": [5, "6"], "R209": [5], "bogus": [1], "R1": "x"}\n```\n'
        )
        report, by_job = summary.split_job_cluster_block(text)
        self.assertNotIn("job-clusters", report)
        self.assertEqual(by_job, {5: ["R25", "R209"], 6: ["R25"]})

    def test_missing_or_invalid_block(self):
        self.assertEqual(summary.split_job_cluster_block(REPORT), (REPORT, None))
        report, by_job = summary.split_job_cluster_block(
            REPORT + "\n```json job-clusters\n{not json\n```\n"
        )
        self.assertIsNone(by_job)
        self.assertNotIn("job-clusters", report)


class MarkdownFallbackTests(unittest.TestCase):
    def test_reads_rows_and_sections_the_dashboard_could_not(self):
        by_job = summary.job_clusters_from_markdown(REPORT)
        self.assertEqual(by_job[1], ["R268"])
        # A range heading still yields its endpoints.
        self.assertEqual(by_job[2], ["R239", "R241"])
        # A row's own ID beats the multi-ID heading above it.
        self.assertEqual(by_job[3], ["R264"])
        self.assertEqual(by_job[4], ["R265"])
        # Links inside the known-stable table's cluster column.
        self.assertEqual(by_job[5], ["R25"])
        self.assertEqual(by_job[6], ["R25"])
        # `DeepSeek-R1` is a model, not a cluster.
        self.assertEqual(by_job[7], ["R110"])
        # TL;DR links sit outside any cluster section.
        self.assertNotIn(9, by_job)

    def test_reads_ids_from_hidden_comments(self):
        # The plain-language format keeps IDs out of the visible text.
        report = f"""## Failures by problem

### <!-- R386 --> 🆕 GPU 0 on `mia1-p02-g28` is faulty — miles · ❌ no fix

| Workflow | Job | Test File | Error |
|---|---|---|---|
| miles ([Nov 4 22:10, rocm10]({RUN})) | {_link(1)} | `test_a.py` | memory fault |

### <!-- R332 · R269 --> Nightly: failures continuing from earlier days — nightly · ✅ fix open

| Problem | Job | Test File |
|---|---|---|
| <!-- R332 --> Qwen3.8-Flash-Next FP8 crashes on MI300 | {_link(2)} | `test_b.py` |
| ROCm 7.2.x only, either problem | {_link(3)} | `test_c.py` |

<details><summary><b>Quiet problems (no action today)</b></summary>

| Problem | Workflows × Jobs | In-flight fix |
|---|---|---|
| <!-- R5 --> VLM perf threshold too high, last seen {_link(4)} | pr-test ×1 | ❌ |
| <!-- R261 --> DeepSeek R1 MXFP4 GSM8K below the bar, last seen {_link(5)} | nightly ×1 | ❌ |

</details>
"""
        by_job = summary.job_clusters_from_markdown(report)
        self.assertEqual(by_job[1], ["R386"])
        self.assertEqual(by_job[2], ["R332"])
        self.assertEqual(by_job[3], ["R332", "R269"])
        self.assertEqual(by_job[4], ["R5"])
        # A visible model name is not read as a cluster when a hidden ID is there.
        self.assertEqual(by_job[5], ["R261"])


class AttachJobClusterMapTests(unittest.TestCase):
    def _map(self, body: str) -> dict:
        m = re.search(r"<!-- ci-monitor-job-clusters:v1 (.*?) -->", body)
        self.assertIsNotNone(m)
        return json.loads(m.group(1))

    def test_agent_block_wins_and_gaps_are_listed(self):
        wf_analyses = {
            "pr-test-amd.yml": [_job(1), _job(2), _job(8, "stage-b (rocm720, 1)", "HF Hub 429")],
            "nightly-test-amd.yml": [_job(5), _job(6)],
        }
        text = REPORT + '\n```json job-clusters\n{"R25": [5, 6], "R240": [2], "R999": [123456]}\n```\n'
        body = summary.attach_job_cluster_map(text, wf_analyses)

        payload = self._map(body)
        # 2 comes from the agent (R240), 1 from the table fallback, and the
        # agent's 123456 is neither analysed nor linked, so it is dropped.
        self.assertEqual(payload["clusters"]["R240"], [2])
        self.assertEqual(payload["clusters"]["R268"], [1])
        self.assertEqual(payload["clusters"]["R25"], [5, 6])
        self.assertNotIn("R999", payload["clusters"])
        self.assertEqual(payload["unclustered"], [8])

        # The unassigned job is listed above the methodology footer, with
        # its per-job cluster name and a link to the job.
        section = body.index("⚠️ Not yet in a cluster")
        self.assertLess(section, body.index("## How this report is generated"))
        self.assertIn(f"| pr-test-amd | HF Hub 429 | [stage-b (rocm720, 1)]({RUN}/job/8) |", body)
        self.assertNotIn("```json job-clusters", body)

    def test_unclustered_section_groups_and_is_capped(self):
        unclustered = [
            ("nightly-test-amd.yml", _job(100 + i, f"nightly-{i}", f"GSM8K below threshold {i % 3}"))
            for i in range(300)
        ]
        section = summary.render_unclustered_section(unclustered, max_chars=4_000)
        self.assertLessEqual(len(section), 4_200)
        self.assertIn("300 analysed failure(s)", section)
        self.assertRegex(section, r"…and \d+ more")
        # Same workflow + per-job cluster -> one row.
        uncapped = summary.render_unclustered_section(unclustered[:6])
        self.assertEqual(uncapped.count("| nightly-test-amd |"), 3)
        self.assertNotIn("more;", uncapped)
        # Jobs sharing a row sit one per line, not joined with " · ".
        self.assertIn(f"[nightly-0]({RUN}/job/100)<br>[nightly-3]({RUN}/job/103) |", uncapped)
        self.assertNotIn(" · [", uncapped)

    def test_section_is_dropped_when_body_is_near_the_limit(self):
        big = REPORT + "\n" + "x" * (summary.ISSUE_BODY_SAFE_CHARS - len(REPORT))
        body = summary.attach_job_cluster_map(big, {"pr-test-amd.yml": [_job(8)]})
        self.assertNotIn("Not yet in a cluster", body)
        self.assertEqual(self._map(body)["unclustered"], [8])

    def test_full_coverage_adds_no_section(self):
        body = summary.attach_job_cluster_map(REPORT, {"pr-test-amd.yml": [_job(1), _job(3)]})
        self.assertNotIn("Not yet in a cluster", body)
        self.assertEqual(self._map(body)["unclustered"], [])

    def test_render_summary_body_keeps_old_behaviour_without_analyses(self):
        body = summary.render_summary_body("2026-10-19 23:16 UTC", REPORT, True)
        self.assertNotIn("ci-monitor-job-clusters", body)
        body = summary.render_summary_body("2026-10-19 23:16 UTC", REPORT, True, {})
        self.assertIn("ci-monitor-job-clusters", body)



class _FixSearchGitHub:
    """Answers ``add_test_file_fix_prs()``'s lookups: runs by ID, and PR search hits by file stem."""

    def __init__(self, hits: dict[str, list[dict]], runs: dict[int, str] | None = None):
        self.hits = hits
        self.runs = runs or {}
        self.queries = []

    def run(self, run_id):
        return {"created_at": self.runs.get(run_id, "2026-12-06T01:10:00Z")}

    def commits_touching(self, path, since):
        return []

    def pr_files(self, number):
        return []

    def pull(self, number):
        return None

    def search_prs(self, query):
        self.queries.append(query)
        return next((v for k, v in self.hits.items() if k in query), [])


SGL_RUN = "https://github.com/sgl-project/sglang/actions/runs/47591608047"
FIX_REPORT = f"""# Daily Cross-Workflow Summary — 2026-12-07

### <!-- R620 · R604 · R606 --> PR Test (rocm10): DeepSeek-V4 stub, Pi0.5, sparse-MLA LSE — pr-test-amd · ✅ fix open for 1
- **In-flight fix**: ✅ [#55667](https://github.com/sgl-project/sglang/pull/55667) · ❌ Pi0.5 · ❌ sparse-MLA LSE.

| Problem | Workflow | Job | Test File | Test Function | Error (one line) |
|---|---|---|---|---|---|
| <!-- R620 --> DeepSeek-V4 stub | pr-test-amd ([Dec 6 01:10, rocm10]({SGL_RUN})) | [`c`]({SGL_RUN}/job/1) | `test_deepseek_v4_amd_tp4.py` | `test_moe_model_handoff[unfused]` | stub |
| <!-- R604 --> Pi0.5 compaction | pr-test-amd ([Dec 6 01:10, rocm10]({SGL_RUN})) | [`d`]({SGL_RUN}/job/3) | `test_pi05_runtime_helpers.py` | `test_compacted` | 386 |
| <!-- R606 --> Sparse-MLA LSE | pr-test-amd ([Dec 6 01:10, rocm10]({SGL_RUN})) | [`b`]({SGL_RUN}/job/2) | `test_dcp_owned_asm_gfx95.py` | `test_asm_sparse_mla_matches_triton[24]` | LSE off |

### <!-- R641 --> LingBot-VLA step count — pr-test-amd · ❌ no fix
- **In-flight fix**: ❌ none found.

| Workflow | Job | Test File | Test Function | Error (one line) |
|---|---|---|---|---|
| pr-test-amd ([Dec 5 13:08, rocm10](https://github.com/sgl-project/sglang/actions/runs/11)) | [`m`](https://github.com/sgl-project/sglang/actions/runs/11/job/5) | `test_lingbot_vla_v2.py` | `test_lingbot_vla_v2_http` | `assert 5 == 10` |
| pr-test-amd ([Dec 6 13:08, rocm10](https://github.com/sgl-project/sglang/actions/runs/12)) | [`m`](https://github.com/sgl-project/sglang/actions/runs/12/job/6) | `test_lingbot_vla_v2.py` | `test_lingbot_vla_v2_http` | `assert 5 == 10` |
"""


def _pr(number, title, merged_at=None):
    return {"number": number, "title": title, "state": "closed" if merged_at else "open",
            "pull_request": {"merged_at": merged_at} if merged_at else {}}


class TestFixPrsByTestFile(unittest.TestCase):
    def _flight(self, out, n):
        return [x for x in out.splitlines() if x.startswith("- **In-flight fix**")][n]

    def test_adds_a_fix_pr_the_agent_missed(self):
        # Dec 7: #55520 named the test, but the report showed ❌ for it.
        gh = _FixSearchGitHub({
            "test_dcp_owned_asm_gfx95": [_pr(47309, "[Perf] [AMD] dsa: add it", "2026-12-02T06:15:53Z"),
                                         _pr(55520, "[Fix] [AMD] dsa: two stages")],
            "test_deepseek_v4_amd_tp4": [_pr(55700, "[Fix] another stub")],
        })
        suspects = [{"cluster": "R606", "repo": "sgl-project/sglang", "pr": 48400, "fix_pr": None}]
        out = summary.add_test_file_fix_prs(FIX_REPORT, suspects, gh)
        line = self._flight(out, 0)
        self.assertIn("· ✅ [#55520](https://github.com/sgl-project/sglang/pull/55520) names the Sparse-MLA LSE test file",
                      line)
        # R620's fix is shown and the line has no ❌ for it: its file is not searched.
        self.assertFalse(any("test_deepseek_v4" in q for q in gh.queries))
        self.assertNotIn("#47309", out)  # merged before the failing run
        self.assertIsNone(suspects[0]["fix_pr"])  # the suspect-PR comments act on it: left alone

    def test_a_problem_whose_suspect_names_a_fix_is_not_searched(self):
        gh = _FixSearchGitHub({"test_pi05": [_pr(55483, "[Fix] pi05: other")]})
        suspects = [{"cluster": "R604", "repo": "sgl-project/sglang", "pr": 55092, "fix_pr": 55596}]
        out = summary.add_test_file_fix_prs(FIX_REPORT, suspects, gh)
        self.assertNotIn("#55483", out)
        self.assertFalse(any("test_pi05" in q for q in gh.queries))

    def test_a_one_problem_section_uses_its_newest_failing_run(self):
        # The section's rows carry no ID: the heading's is theirs. A PR merged after the Dec 5 run
        # but before the Dec 6 one was in the newest run, which still failed.
        runs = {11: "2026-12-05T13:08:00Z", 12: "2026-12-06T13:08:00Z"}
        gh = _FixSearchGitHub({"test_lingbot_vla_v2": [_pr(55700, "[Fix] lingbot", "2026-12-05T20:00:00Z")]}, runs)
        self.assertNotIn("#55700", summary.add_test_file_fix_prs(FIX_REPORT, [], gh))
        gh = _FixSearchGitHub({"test_lingbot_vla_v2": [_pr(55822, "[Fix] lingbot")]}, runs)
        line = self._flight(summary.add_test_file_fix_prs(FIX_REPORT, [], gh), 1)
        self.assertEqual(line, "- **In-flight fix**: ❌ none found · ✅ [#55822](https://github.com/sgl-project/"
                               "sglang/pull/55822) names the LingBot-VLA step count test file")

    def test_a_grouped_none_found_is_for_every_problem_and_new_marks_are_dropped(self):
        report = (FIX_REPORT.replace("✅ [#55667](https://github.com/sgl-project/sglang/pull/55667) · ❌ Pi0.5 · ❌ "
                                     "sparse-MLA LSE.", "❌ none found.")
                  .replace("<!-- R641 --> LingBot", "<!-- R641 --> 🆕 LingBot"))
        gh = _FixSearchGitHub({"test_dcp_owned_asm_gfx95": [_pr(55520, "[Fix] x")],
                               "test_lingbot_vla_v2": [_pr(55822, "[Fix] lingbot")]})
        out = summary.add_test_file_fix_prs(report, [], gh)
        self.assertIn("❌ none found · ✅ [#55520]", self._flight(out, 0))
        self.assertTrue(any("test_deepseek_v4" in q for q in gh.queries))
        self.assertTrue(self._flight(out, 1).endswith("names the LingBot-VLA step count test file"))

    def test_leaves_a_section_without_a_missing_fix_alone(self):
        report = FIX_REPORT.replace(" · ❌ Pi0.5 · ❌ sparse-MLA LSE.", "").replace("❌ none found.", "✅ [#1](x)")
        gh = _FixSearchGitHub({"test_": [_pr(55520, "[Fix] x")]})
        self.assertEqual(summary.add_test_file_fix_prs(report, [], gh), report)
        self.assertEqual(gh.queries, [])

    def test_render_keeps_the_report_when_the_lookup_fails(self):
        class Broken:
            def run(self, run_id):
                raise RuntimeError("API down")
        body = summary.render_summary_body("2026-12-07 03:26 UTC", FIX_REPORT, True, gh=Broken())
        self.assertIn("❌ sparse-MLA LSE", body)

if __name__ == "__main__":
    unittest.main()
