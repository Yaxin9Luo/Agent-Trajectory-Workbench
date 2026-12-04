from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from tests.fixtures import PNG_BASE64, make_claude_session, write_json
from trajectory_workbench.server import create_server
from trajectory_workbench.service import WorkbenchService
from trajectory_workbench.store import Store


ROOT = Path(__file__).parents[1]


class NoJev:
    def available(self) -> bool:
        return False


def make_slides_trial(
    root: Path,
    *,
    task_id: str,
    trial_name: str,
    html_body: str,
    final_text: str,
    blind_look: bool = False,
    effective_look: bool = False,
    embed_base64_in_output: bool = False,
) -> Path:
    """Create a synthetic sandbox-Slides Harbor trial with ATIF transcript."""
    steps = [
        {"step_id": 1, "source": "system", "message": "You are a slides agent."},
        {
            "step_id": 2,
            "source": "user",
            "message": (
                "Create an HTML slides presentation deck under /workspace/output/slides.html.\n"
                "Input file inventory (JSON): [{\"path\": \"/workspace/input/brief.txt\"}]\n"
            ),
            "timestamp": "2026-11-10T00:00:00Z",
        },
        {
            "step_id": 3,
            "source": "agent",
            "message": "",
            "reasoning_content": "First let me inspect /workspace/input/brief.txt and build the HTML deck.",
            "timestamp": "2026-11-10T00:00:05Z",
            "tool_calls": [
                {
                    "tool_call_id": "c-write",
                    "function_name": "Write",
                    "arguments": {"file_path": "/workspace/output/slides.html", "content": html_body},
                }
            ],
            "observation": {
                "results": [{"source_call_id": "c-write", "content": "File created successfully at: /workspace/output/slides.html"}]
            },
        },
        {
            "step_id": 4,
            "source": "agent",
            "message": "",
            "reasoning_content": "Now render the slides with playwright.",
            "timestamp": "2026-11-10T00:00:10Z",
            "tool_calls": [
                {
                    "tool_call_id": "c-render",
                    "function_name": "Bash",
                    "arguments": {"command": "python render_playwright.py --out /tmp/s01.png"},
                }
            ],
            "observation": {
                "results": [
                    {
                        "source_call_id": "c-render",
                        "content": (
                            f"Rendered s01.png data:image/png;base64,{PNG_BASE64 * 8} done"
                            if embed_base64_in_output
                            else "Rendered s01.png ok"
                        ),
                    }
                ]
            },
        },
    ]
    next_id = 5
    if blind_look or effective_look:
        img_part = json.dumps({"type": "image", "source": {"type": "base64", "data": PNG_BASE64, "media_type": "image/png"}})
        steps.append({
            "step_id": next_id,
            "source": "agent",
            "message": "",
            "reasoning_content": "Let me inspect the rendered screenshot.",
            "timestamp": "2026-11-10T00:00:15Z",
            "tool_calls": [{"tool_call_id": "c-look", "function_name": "Read", "arguments": {"file_path": "/tmp/s01.png"}}],
            "observation": {
                "results": [
                    {
                        "source_call_id": "c-look",
                        "content": img_part,
                    }
                ]
            },
        })
        next_id += 1
        steps.append({
            "step_id": next_id,
            "source": "agent",
            "message": "",
            "reasoning_content": (
                "The image came back as image omitted; I cannot see the screenshots in this session."
                if blind_look
                else "Slide 1 looks clean and legible."
            ),
            "timestamp": "2026-11-10T00:00:18Z",
            "tool_calls": [{"tool_call_id": "c-check", "function_name": "Bash", "arguments": {"command": "ls /workspace/output"}}],
            "observation": {"results": [{"source_call_id": "c-check", "content": "slides.html"}]},
        })
        next_id += 1

    steps.append({
        "step_id": next_id,
        "source": "agent",
        "message": final_text,
        "reasoning_content": "Wrapping up the final response.",
        "timestamp": "2026-11-10T00:00:25Z",
    })

    write_json(
        root / "agent" / "trajectory.json",
        {
            "schema_version": "ATIF-v1.8",
            "session_id": trial_name,
            "trajectory_id": trial_name,
            "agent": {"name": "claude-code", "version": "2.1", "model_name": "test-model"},
            "steps": steps,
            "final_metrics": {"total_prompt_tokens": 2000, "total_completion_tokens": 500},
        },
    )
    write_json(
        root / "result.json",
        {
            "task_name": task_id,
            "trial_name": trial_name,
            "verifier_result": {"rewards": {"reward": 0.5}},
        },
    )
    return root


def write_v4_reward(
    work_root: Path,
    task_id: str,
    *,
    R: float | None,
    tier: int | None,
    tier_name: str | None,
    masked: bool = False,
    failed: list[dict] | None = None,
    scorer: str = "2026-11-10.21",
    failed_stage: str | None = None,
) -> None:
    payload = {
        "artifact_id": task_id,
        "R": R,
        "masked": masked,
        "tier": tier,
        "tier_name": tier_name,
        "scorer": scorer,
        "m": 0.9,
        "q": 0.8,
        "a_L3": 0.7 if tier == 4 else None,
        "failed_stage": failed_stage,
        "ledger": failed or [],
    }
    write_json(work_root / "work" / task_id / "reward.json", payload)


class AgentApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.db = self.base / "index.db"
        self.service = WorkbenchService(Store(self.db), analyzer=NoJev(), reviewer="human-reviewer")
        self.server = create_server("127.0.0.1", 0, self.db, service=self.service)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

        # Populate collection A ("slides-a"): 2 rollouts on task-1 (high + low spread) + 1 masked on task-2
        html_deck = "<!doctype html><html><body><h1 class=\"title\">Solar Energy Deck</h1><p class=\"body\">Quarterly metrics overview text</p></body></html>"
        ep_high = self.base / "runs_a" / "episodes" / "g1_i0_a1" / "trial"
        ep_low = self.base / "runs_a" / "episodes" / "g1_i1_a1" / "trial"
        ep_mask = self.base / "runs_a" / "episodes" / "g2_i2_a1" / "trial"
        make_slides_trial(
            ep_high, task_id="task-1", trial_name="t1-hi", html_body=html_deck,
            final_text="All checks passed and verified.", effective_look=True,
        )
        make_slides_trial(
            ep_low, task_id="task-1", trial_name="t1-lo", html_body=html_deck,
            final_text="All checks passed with zero errors.", blind_look=True, embed_base64_in_output=True,
        )
        make_slides_trial(
            ep_mask, task_id="task-2", trial_name="t2-m", html_body=html_deck,
            final_text="Deck complete.", blind_look=False,
        )
        self.service.import_path(str(ep_high), "slides-a")
        self.service.import_path(str(ep_low), "slides-a")
        self.service.import_path(str(ep_mask), "slides-a")

        # Attach v4 rewards matched by per-episode runs_root
        rw_high = self.base / "rw_hi"
        rw_low = self.base / "rw_lo"
        rw_mask = self.base / "rw_mask"
        write_v4_reward(rw_high, "task-1", R=0.88, tier=4, tier_name="pass")
        write_v4_reward(
            rw_low,
            "task-1",
            R=0.25,
            tier=2,
            tier_name="L1 major",
            failed=[
                {
                    "id": "layout.text_overlap",
                    "layer": "L1",
                    "severity": "major",
                    "pass": False,
                    "slides": [1],
                    "evidence": {
                        "viewport": "1920x1080",
                        "note": "1 overlap on slide 1",
                        "boxes": [{"text": "body · 12 px · Quarterly metrics overview text"}],
                    },
                }
            ],
        )
        write_v4_reward(rw_mask, "task-2", R=None, tier=None, tier_name=None, masked=True, failed_stage="sanity")
        self.service.import_v4_reward(str(rw_high), "rw-hi", str(ep_high))
        self.service.import_v4_reward(str(rw_low), "rw-lo", str(ep_low))
        self.service.import_v4_reward(str(rw_mask), "rw-mask", str(ep_mask))

        # Collection B ("slides-b"): 1 rollout on task-1 (overlap = 1) for --vs comparison
        ep_b = self.base / "runs_b" / "episodes" / "g10_i0_a1" / "trial"
        make_slides_trial(
            ep_b, task_id="task-1", trial_name="t1-b", html_body=html_deck,
            final_text="All checks passed.", effective_look=True,
        )
        self.service.import_path(str(ep_b), "slides-b")
        rw_b = self.base / "rw_b"
        write_v4_reward(rw_b, "task-1", R=0.92, tier=4, tier_name="pass")
        self.service.import_v4_reward(str(rw_b), "rw-b", str(ep_b))

        # Collection C ("plain-code"): normal Claude Code session with no v4 reward and no slides signals
        cc = make_claude_session(self.base / "cc" / "session.jsonl")
        self.service.import_path(str(cc), "plain-code")

        # Resolve IDs
        items_a = self.service.list_trajectories(collection="slides-a", episodes=True)["items"]
        self.id_high = next(i["id"] for i in items_a if i["run_id"] == "t1-hi")
        self.id_low = next(i["id"] for i in items_a if i["run_id"] == "t1-lo")
        self.id_mask = next(i["id"] for i in items_a if i["run_id"] == "t2-m")
        self.id_plain = self.service.list_trajectories(collection="plain-code", episodes=True)["items"][0]["id"]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.service.store.close()
        self.temp.cleanup()

    def cli(self, *args: str) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if k != "TYPESAFE_API_KEY"}
        env.update(PYTHONPATH=str(ROOT / "src"), HOME=str(self.base), TRAJECTORY_WORKBENCH_REVIEWER="human-reviewer")
        return subprocess.run(
            [
                sys.executable, "-m", "trajectory_workbench",
                "--db", str(self.db),
                "--registry", str(self.base / "no-registry.json"),
                *args,
            ],
            env=env, cwd=ROOT, capture_output=True, text=True, timeout=60,
        )

    def http(self, path: str, *, method: str = "GET", body: object | None = None) -> tuple[int, bytes, dict[str, str]]:
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            self.url + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"} if method == "POST" else {},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read(), dict(resp.headers)

    def test_show_cli_and_http_with_reward_link_checks_and_step_parity(self) -> None:
        # CLI Markdown default
        proc = self.cli("show", self.id_low)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        md = proc.stdout
        self.assertIn("tier 2 (L1 major)", md)
        self.assertIn("R = 0.2500", md)
        self.assertIn("layout.text_overlap", md)
        self.assertIn("最后改动步 3", md)
        self.assertIn("之后未看图", md)
        self.assertIn("模型说看不到的看图: **1**", md)
        self.assertIn("All checks passed with zero errors.", md)
        # Base64 & full HTML must not leak into default summary
        self.assertNotIn(PNG_BASE64, md)
        self.assertNotIn("<!doctype html><html>", md)
        # Must explain what is folded and how to drill down
        self.assertIn("--steps A-B", md)

        # CLI JSON & step number parity with reader get_messages()
        proc_json = self.cli("show", self.id_low, "--format", "json")
        self.assertEqual(proc_json.returncode, 0, proc_json.stderr)
        data = json.loads(proc_json.stdout)
        reader_steps = [m["step"] for m in self.service.get_messages(self.id_low, limit=500)["items"]]
        digest_steps = [row["step"] for row in data["steps_table"]]
        self.assertEqual(digest_steps, reader_steps)
        self.assertEqual(data["v4_reward"]["failed_checks"][0]["last_edit_step"], 3)
        self.assertEqual(data["design_behaviour"]["blind_looks"], 1)
        self.assertEqual(data["design_behaviour"]["looks"], 0)
        self.assertTrue(data["design_behaviour"]["rendered_after_last_change"])

        # HTTP Markdown & JSON endpoints (read-only, no annotations required)
        st, body, hdrs = self.http(f"/api/trajectories/{self.id_low}/digest.md")
        self.assertEqual(st, 200)
        self.assertIn("text/markdown", hdrs["Content-Type"])
        self.assertEqual(body.decode("utf-8"), md)

        st_j, body_j, hdrs_j = self.http(f"/api/trajectories/{self.id_low}/digest.json")
        self.assertEqual(st_j, 200)
        self.assertIn("application/json", hdrs_j["Content-Type"])
        self.assertEqual(json.loads(body_j)["id"], self.id_low)

    def test_show_expanded_steps_strips_base64_and_handles_bounds(self) -> None:
        # Expand step 4 which has embedded data:image/png;base64 in tool output
        proc = self.cli("show", self.id_low, "--steps", "3-4")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("### Step 3", proc.stdout)
        self.assertIn("### Step 4", proc.stdout)
        self.assertIn("Thinking", proc.stdout)
        self.assertIn("[base64 image/png omitted", proc.stdout)
        self.assertNotIn(PNG_BASE64, proc.stdout)

        # Partially out-of-bounds range is clamped with a clear notice
        partial = self.cli("show", self.id_low, "--steps", "6-99")
        self.assertEqual(partial.returncode, 0, partial.stderr)
        self.assertIn("已截断到有效范围", partial.stdout)

        # Completely out-of-bounds range fails cleanly (CLI non-zero, HTTP 400)
        oob = self.cli("show", self.id_low, "--steps", "99-120")
        self.assertNotEqual(oob.returncode, 0)
        self.assertIn("outside", oob.stderr)
        with self.assertRaises(urllib.error.HTTPError) as err:
            self.http(f"/api/trajectories/{self.id_low}/digest.md?steps=99-120")
        self.assertEqual(err.exception.code, 400)
        err.exception.close()

        # Non-existent trajectory id fails cleanly (CLI non-zero, HTTP 404)
        missing = self.cli("show", "0000000000000000")
        self.assertNotEqual(missing.returncode, 0)
        with self.assertRaises(urllib.error.HTTPError) as err404:
            self.http("/api/trajectories/0000000000000000/digest.md")
        self.assertEqual(err404.exception.code, 404)
        err404.exception.close()

    def test_show_no_reward_and_plain_coding_session(self) -> None:
        proc = self.cli("show", self.id_plain)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("v4 reward**: 无", proc.stdout)
        self.assertIn("非 Sandbox Slides 任务", proc.stdout)
        self.assertIn("不适用", proc.stdout)

        # Masked reward case
        proc_mask = self.cli("show", self.id_mask)
        self.assertEqual(proc_mask.returncode, 0, proc_mask.stderr)
        self.assertIn("masked", proc_mask.stdout)
        self.assertIn("sanity", proc_mask.stdout)

    def test_digest_single_and_vs_cli_and_http(self) -> None:
        proc = self.cli("digest", "--collection", "slides-a")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        md = proc.stdout
        self.assertIn("# Collection Digest: `slides-a`", md)
        self.assertIn("R 均值", md)
        self.assertIn("claim_passed_below_top", md)
        self.assertIn(self.id_high, md)
        self.assertIn(self.id_low, md)
        self.assertIn("声称通过但没到最高档", md)
        self.assertIn("看不到图未披露", md)

        # Side-by-side --vs comparison with overlap count
        vs = self.cli("digest", "--collection", "slides-a", "--vs", "slides-b")
        self.assertEqual(vs.returncode, 0, vs.stderr)
        self.assertIn("重合题数: 1", vs.stdout)
        self.assertIn("差值 (B - A)", vs.stdout)

        # HTTP endpoints (both /api/digest.md and /api/collections/<name>/digest.md and JSON)
        st, body, hdrs = self.http("/api/digest.md?collection=slides-a")
        self.assertEqual(st, 200)
        self.assertIn("text/markdown", hdrs["Content-Type"])
        self.assertEqual(body.decode("utf-8"), md)

        st2, body2, _ = self.http("/api/collections/slides-a/digest.md?vs=slides-b")
        self.assertEqual(st2, 200)
        self.assertEqual(body2.decode("utf-8"), vs.stdout)

        st3, body3, _ = self.http("/api/digest.json?collection=slides-a")
        self.assertEqual(st3, 200)
        parsed = json.loads(body3)
        self.assertEqual(parsed["collection"], "slides-a")
        self.assertEqual(len(parsed["noteworthy"]), 6)

        # Plain coding collection without v4 reward also digests cleanly
        plain = self.cli("digest", "--collection", "plain-code")
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertIn("无 v4 reward", plain.stdout)

        # Unknown collection returns error (CLI non-zero, HTTP 400)
        bad = self.cli("digest", "--collection", "does-not-exist")
        self.assertNotEqual(bad.returncode, 0)
        with self.assertRaises(urllib.error.HTTPError) as err:
            self.http("/api/digest.md?collection=does-not-exist")
        self.assertEqual(err.exception.code, 400)
        err.exception.close()

    def test_list_filters_and_search_cli(self) -> None:
        # Bare `list` preserves collections JSON
        bare = self.cli("list")
        self.assertEqual(bare.returncode, 0, bare.stderr)
        self.assertIn("collections", json.loads(bare.stdout))

        # Filtered list: multi-flag intersection + tier + check + JSON/ids
        p_not_top = self.cli(
            "list", "--collection", "slides-a",
            "--flag", "claim_all_passed", "--flag", "blind_undisclosed",
            "--tier", "not_top", "--check", "layout.text_overlap", "--format", "json",
        )
        self.assertEqual(p_not_top.returncode, 0, p_not_top.stderr)
        payload = json.loads(p_not_top.stdout)
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["items"][0]["id"], self.id_low)
        self.assertEqual(payload["items"][0]["design_behaviour"]["blind_looks"], 1)

        p_top = self.cli("list", "--collection", "slides-a", "--tier", "top", "--ids-only")
        self.assertEqual(p_top.returncode, 0, p_top.stderr)
        self.assertEqual(p_top.stdout.strip().splitlines(), [self.id_high])

        # Search CLI text & JSON
        s_txt = self.cli("search", "playwright", "--collection", "slides-a")
        self.assertEqual(s_txt.returncode, 0, s_txt.stderr)
        self.assertIn(self.id_low, s_txt.stdout)
        self.assertIn("step 4", s_txt.stdout)

        s_json = self.cli("search", "playwright", "--collection", "slides-a", "--json")
        self.assertEqual(s_json.returncode, 0, s_json.stderr)
        sp = json.loads(s_json.stdout)
        self.assertGreaterEqual(sp["hits"], 3)
        self.assertTrue(any(r["id"] == self.id_low for r in sp["results"]))

    def test_annotate_writeback_isolated_from_human_review_stats(self) -> None:
        # Write via CLI annotate
        proc = self.cli(
            "annotate", self.id_low,
            "--step", "3",
            "--note", "Wrote deck without fixing overlap",
            "--agent", "claude-audit",
            "--label", "no_verify",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        saved = json.loads(proc.stdout)
        self.assertEqual(saved["reviewer"], "agent:claude-audit")
        self.assertEqual(saved["step"], 3)

        # Also test HTTP POST with agent field (strips duplicate agent: prefix)
        st, body, _ = self.http(
            f"/api/trajectories/{self.id_low}/annotations",
            method="POST",
            body={"step": 5, "note": "Blind image read", "agent": "agent:codex"},
        )
        self.assertEqual(st, 200)
        saved2 = json.loads(body)
        self.assertEqual(saved2["reviewer"], "agent:codex")

        # Appears in show output and GET annotations
        shown = self.cli("show", self.id_low).stdout
        self.assertIn("[Agent:claude-audit]", shown)
        self.assertIn("Wrote deck without fixing overlap", shown)

        # Must NOT count as human review in collections, stats, list, or queue
        cols = self.service.list_collections()["collections"]
        col_a = next(c for c in cols if c["collection"] == "slides-a")
        self.assertEqual(col_a["reviewed"], 0)
        self.assertEqual(self.service.stats("slides-a")["reviews"]["count"], 0)
        self.assertEqual(self.service.list_trajectories(collection="slides-a", reviewed=True)["total"], 0)

        # Human reviewer can delete an agent annotation from the UI endpoint
        st_del, _, _ = self.http(f"/api/trajectories/{self.id_low}/annotations/{saved['id']}", method="DELETE")
        self.assertEqual(st_del, 200)
        remaining = self.service.annotations(self.id_low)
        self.assertEqual([r["id"] for r in remaining], [saved2["id"]])

        # Out-of-bounds step on annotate fails cleanly
        bad_step = self.cli("annotate", self.id_low, "--step", "999", "--note", "x", "--agent", "claude")
        self.assertNotEqual(bad_step.returncode, 0)

    def test_read_only_endpoints_have_no_side_effects(self) -> None:
        before_ann = self.service.annotations(self.id_low)
        before_rev = self.service.store.reviews()
        self.http(f"/api/trajectories/{self.id_low}/digest.md")
        self.http(f"/api/trajectories/{self.id_low}/digest.json?steps=1-3")
        self.http("/api/digest.md?collection=slides-a&vs=slides-b")
        self.http("/api/digest.json?collection=slides-a")
        self.assertEqual(self.service.annotations(self.id_low), before_ann)
        self.assertEqual(self.service.store.reviews(), before_rev)

    def test_same_step_change_then_render_and_failed_render_tracking(self) -> None:
        from trajectory_workbench import artifact, digest

        events = [
            {"step": 10, "tool_id": "t1", "kind": "change", "path": "/workspace/output/slides.html"},
            {"step": 10, "tool_id": "t2", "kind": "render", "failed": False},
            {"step": 11, "tool_id": "t3", "kind": "render", "failed": True},
        ]
        beh = artifact.behaviour(events, 12)
        self.assertTrue(beh["rendered_after_last_change"])
        self.assertEqual(beh["last_render_step"], 11)
        summary_db = digest._design_from_artifacts(
            {"design_behaviour": beh},
            {"behaviour": beh, "events": events},
            sandbox_slides_task=True,
        )
        self.assertTrue(summary_db["rendered_after_last_change"])
        self.assertTrue(summary_db["rendered_ok_after_last_change"])
        self.assertTrue(summary_db["last_render_failed"])
        self.assertEqual(summary_db["renders_failed"], 1)


if __name__ == "__main__":
    unittest.main()
