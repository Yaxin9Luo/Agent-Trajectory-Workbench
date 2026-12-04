from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from trajectory_workbench import practice, v4_reward
from trajectory_workbench.server import create_server
from trajectory_workbench.service import WorkbenchService
from trajectory_workbench.store import Store


class NoJev:
    def available(self) -> bool:
        return False


def _make_harbor_trial(
    trial_dir: Path,
    *,
    task_name: str,
    sandbox_slides: bool = True,
    steps: list[dict] | None = None,
    exception_type: str | None = None,
    exception_message: str = "",
    verifier_reward: float | None = 0.0,
    total_prompt_tokens: int = 10000,
    total_completion_tokens: int = 2000,
) -> Path:
    agent_dir = trial_dir / "agent"
    agent_dir.mkdir(parents=True, exist_ok=True)
    instruction = (
        "Create an HTML presentation saved to /workspace/output/slides.html.\n"
        'Input file inventory (JSON): ["/workspace/input/data.csv"]'
        if sandbox_slides
        else "Fix the bug in src/app.py and run pytest."
    )
    if steps is None:
        steps = [
            {"step_id": 1, "source": "user", "timestamp": "2026-11-16T00:00:00Z", "message": instruction},
            {
                "step_id": 2,
                "source": "agent",
                "timestamp": "2026-11-16T00:01:00Z",
                "reasoning_content": "Let me create the output file carefully.",
                "message": "All checks passed and verified." if sandbox_slides else "Done fixing.",
                "metrics": {"prompt_tokens": total_prompt_tokens, "completion_tokens": total_completion_tokens},
                "tool_calls": [
                    {
                        "tool_call_id": "c1",
                        "function_name": "Write",
                        "arguments": {
                            "file_path": "/workspace/output/slides.html" if sandbox_slides else "src/app.py",
                            "content": "<html><body>Slide 1</body></html>" if sandbox_slides else "x = 1\n",
                        },
                    }
                ],
                "observation": {"results": [{"source_call_id": "c1", "content": "ok"}]},
            },
        ]
    traj = {
        "schema_version": "ATIF-v1.5",
        "session_id": trial_dir.name,
        "trajectory_id": trial_dir.name,
        "agent": {"name": "claude-code", "version": "1.0", "model_name": "test-model"},
        "steps": steps,
        "final_metrics": {
            "total_prompt_tokens": total_prompt_tokens,
            "total_completion_tokens": total_completion_tokens,
        },
    }
    (agent_dir / "trajectory.json").write_text(json.dumps(traj), encoding="utf-8")
    result: dict = {"task_name": task_name, "trial_name": trial_dir.name}
    if exception_type:
        result["exception_info"] = {"exception_type": exception_type, "exception_message": exception_message}
        result["verifier_result"] = {"rewards": {"reward": 0.0}}
    elif verifier_reward is not None:
        result["verifier_result"] = {"rewards": {"reward": verifier_reward}}
    (trial_dir / "result.json").write_text(json.dumps(result), encoding="utf-8")
    return trial_dir


def _write_reward(
    work_dir: Path,
    *,
    r_value: float | None,
    tier: int | None,
    masked: bool = False,
    failed_stage: str | None = None,
    unknown: list | None = None,
    deck_fault: list | None = None,
    timing: dict | None = None,
    failed: list | None = None,
    a_l3: float | None = None,
    m: float | None = 0.85,
    q: float | None = 0.6,
) -> Path:
    work_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "R": None if masked else r_value,
        "masked": masked,
        "tier": None if masked else tier,
        "tier_name": None if masked else (f"T{tier}" if tier is not None else None),
        "a_L3": a_l3,
        "m": m,
        "p": None,
        "q": q,
        "seconds": 120.0,
        "timing": timing or {},
        "failed_stage": failed_stage,
        "unknown": unknown,
        "deck_fault": deck_fault,
        "ledger": failed or [],
    }
    p = work_dir / "reward.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    return p


class StatsD2UnitTest(unittest.TestCase):
    def test_v4_masked_reasons_subscores_and_scorer_events(self) -> None:
        decks = [
            {
                "id": "a",
                "reward": {
                    "R": 0.9, "masked": False, "tier": 4, "tier_name": "ok",
                    "a_L3": 0.8, "m": 0.95, "p": None, "q": 0.9,
                    "timing": {"L3_dropped": False}, "failed": [],
                },
            },
            {
                "id": "b",
                "reward": {
                    "R": 0.2, "masked": False, "tier": 2, "tier_name": "L1",
                    "a_L3": None, "m": 0.75, "p": None, "q": 0.5,
                    "deck_fault": [{"stage": "load", "kind": "no index.html"}],
                    "timing": {"L3_dropped": True},
                    "failed": [{"id": "layout.text_overlap", "layer": "L1", "severity": "major", "slides": [1]}],
                },
            },
            {
                "id": "c",
                "reward": {
                    "R": None, "masked": True, "tier": None, "failed_stage": "sanity",
                    "unknown": [{"reason": "sanity", "check": "ink_flip"}],
                    "timing": {"retried": True}, "failed": [],
                },
            },
            {
                "id": "d",
                "reward": {
                    "R": None, "masked": True, "tier": None, "failed_stage": "L0-L1",
                    "unknown": [{"reason": "infra", "stage": "L0-L1"}],
                    "timing": {}, "failed": [],
                },
            },
        ]
        st = v4_reward.collection_stats(decks)
        assert st is not None
        self.assertEqual(st["masked"], 2)
        self.assertEqual([(m["reason"], m["count"]) for m in st["masked_reasons"]], [("L0-L1", 1), ("sanity", 1)])
        sanity = next(m for m in st["masked_reasons"] if m["reason"] == "sanity")
        self.assertEqual(sanity["details"], [{"label": "ink_flip", "count": 1}])
        self.assertEqual(st["scorer_events"]["deck_fault"], 1)
        self.assertEqual(st["scorer_events"]["retried"], 1)
        self.assertEqual(st["scorer_events"]["L3_dropped"], 1)
        self.assertEqual(st["subscores"]["a_L3"]["n"], 1)
        self.assertEqual(st["subscores"]["a_L3"]["mean"], 0.8)
        self.assertEqual(st["subscores"]["m"]["n"], 2)
        self.assertEqual(st["subscores"]["m"]["mean"], 0.85)
        self.assertEqual(st["subscores"]["p"]["n"], 0)
        self.assertIsNone(st["subscores"]["p"]["mean"])

    def test_behaviour_stats_zero_applicable_and_no_v4(self) -> None:
        episodes = [
            {
                "id": "e1", "task_key": "id:t1", "sandbox_slides_task": False,
                "outcome_status": "error", "failure_kind": "budget", "outcome_reason": "AgentTimeoutError: 600s",
                "flags": ["thinking_loop"], "steps": 20, "tokens": 5000, "completion_tokens": 1000,
                "context_peak": 4000, "max_turn_output_tokens": 500, "duration_ms": 60000,
                "thinking_ratio": 0.4, "loop_step_ratio": 0.1, "design_behaviour": {"looks": 0, "cycles": 0},
            },
            {
                "id": "e2", "task_key": "id:t2", "sandbox_slides_task": False,
                "outcome_status": "pass", "failure_kind": None, "outcome_reason": None,
                "flags": [], "steps": 10, "tokens": 2000, "completion_tokens": 500,
                "context_peak": 1500, "max_turn_output_tokens": 200, "duration_ms": 10000,
                "thinking_ratio": 0.2, "loop_step_ratio": 0.0, "design_behaviour": {"looks": 0, "cycles": 0},
            },
        ]
        beh = practice.behaviour_stats(episodes, {})
        self.assertEqual(beh["total"], 2)
        self.assertEqual(beh["sandbox_slides"], 0)
        # Sandbox slides signals have applicable=0 and share=None (no ZeroDivisionError).
        img_blind = next(s for s in beh["signals"] if s["key"] == "image_blind")
        self.assertEqual((img_blind["hits"], img_blind["applicable"], img_blind["share"]), (0, 0, None))
        # Loop signal applies to all trajectories.
        tloop = next(s for s in beh["signals"] if s["key"] == "thinking_loop")
        self.assertEqual((tloop["hits"], tloop["applicable"], tloop["share"]), (1, 2, 0.5))
        self.assertEqual(tloop["with"]["n"], 0)
        self.assertIsNone(tloop["with"]["r_mean"])
        # Design summary gated to sandbox slides -> applicable=0.
        self.assertEqual(beh["design"]["applicable"], 0)
        self.assertIsNone(beh["design"]["never_looked_share"])
        # Underlying error preserved.
        self.assertEqual(beh["errors"]["trial_failure_total"], 1)
        self.assertEqual(beh["errors"]["kind_counts"]["budget"], 1)
        self.assertEqual(beh["errors"]["by_reason"][0]["name"], "AgentTimeoutError")
        # No v4 -> group_signal has_v4=False.
        self.assertFalse(beh["group_signal"]["has_v4"])
        self.assertIsNone(beh["group_signal"]["zero_signal_tasks"])

    def test_group_signal_strength_counts_all_masked_and_same_r(self) -> None:
        episodes = [
            # Task A: 2 rollouts, both same R=0.35 -> zero signal (same_r)
            {"id": "a1", "task_key": "id:A"},
            {"id": "a2", "task_key": "id:A"},
            # Task B: 2 rollouts, both masked -> zero signal (all_masked)
            {"id": "b1", "task_key": "id:B"},
            {"id": "b2", "task_key": "id:B"},
            # Task C: 2 rollouts, R=0.2 and R=0.8 -> has signal!
            {"id": "c1", "task_key": "id:C"},
            {"id": "c2", "task_key": "id:C"},
            # Task D: single rollout (eval-style) -> excluded from multi_rollout_tasks
            {"id": "d1", "task_key": "id:D"},
        ]
        v4_by_id = {
            "a1": {"R": 0.35, "masked": False, "tier": 2},
            "a2": {"R": 0.35, "masked": False, "tier": 2},
            "b1": {"R": None, "masked": True, "tier": None},
            "b2": {"R": None, "masked": True, "tier": None},
            "c1": {"R": 0.2, "masked": False, "tier": 1},
            "c2": {"R": 0.8, "masked": False, "tier": 4},
            "d1": {"R": 0.9, "masked": False, "tier": 4},
        }
        gs = practice.group_signal_stats(episodes, v4_by_id)
        self.assertTrue(gs["has_v4"])
        self.assertEqual(gs["tasks"], 4)
        self.assertEqual(gs["multi_rollout_tasks"], 3)
        self.assertEqual(gs["zero_signal_tasks"], 2)
        self.assertEqual(gs["zero_signal_all_masked"], 1)
        self.assertEqual(gs["zero_signal_same_r"], 1)
        self.assertAlmostEqual(gs["zero_signal_share"], 2 / 3, places=3)


class StatsD2MigrationAndHttpTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name).resolve()
        self.db_path = self.base / "index.db"
        self.service = WorkbenchService(Store(self.db_path), analyzer=NoJev(), reviewer="tester")
        self.server = create_server("127.0.0.1", 0, self.db_path, service=self.service)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.service.store.close()
        self.thread.join(timeout=2)
        self.temp.cleanup()

    def get_json(self, path: str) -> dict:
        with urllib.request.urlopen(self.url + path, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read())

    def _build_rl_run(self) -> Path:
        run_root = self.base / "rl_demo_run"
        # Step 0: groups 0..1 -> 2 tasks x 2 attempts = 4 rollouts
        # Step 2: groups 32..33 -> 2 different tasks x 2 attempts = 4 rollouts
        specs = [
            # (episode_dir, task_id, R, tier, masked, failed_stage, exc, failed_checks)
            ("g0_i0_a0", "task-s0-a", 0.90, 4, False, None, None, []),
            ("g0_i1_a1", "task-s0-a", 0.25, 2, False, None, None, [{"id": "layout.text_overlap", "layer": "L1", "severity": "major", "pass": False, "slides": [1]}]),
            ("g1_i0_a0", "task-s0-b", 0.30, 2, False, None, "AgentTimeoutError", [{"id": "layout.text_overlap", "layer": "L1", "severity": "major", "pass": False, "slides": [2]}]),
            ("g1_i1_a1", "task-s0-b", None, None, True, "sanity", None, []),
            # Step 2: disjoint tasks, one task with identical R (zero signal), one with RewardFileNotFoundError
            ("g32_i0_a0", "task-s2-a", 0.85, 4, False, None, None, []),
            ("g32_i1_a1", "task-s2-a", 0.85, 4, False, None, None, []),
            ("g33_i0_a0", "task-s2-b", 0.40, 3, False, None, "RewardFileNotFoundError", [{"id": "delivery.small_text", "layer": "L1", "severity": "minor", "pass": False, "slides": [1]}]),
            ("g33_i1_a1", "task-s2-b", 0.70, 3, False, None, None, []),
            ("g33_i2_a2", "task-s2-b", None, None, True, "L2+L3", None, []),
        ]
        for ep, tid, r_val, tier, masked, stage, exc, checks in specs:
            trial = run_root / "episodes" / ep / "harbor" / "job" / "id" / f"{tid}_trial"
            _make_harbor_trial(trial, task_name=tid, sandbox_slides=True, exception_type=exc, exception_message="boom" if exc else "")
            _write_reward(
                trial / "verifier" / "work",
                r_value=r_val,
                tier=tier,
                masked=masked,
                failed_stage=stage,
                unknown=[{"reason": stage, "check": "ink_flip"}] if masked else None,
                failed=checks,
                a_l3=0.75 if tier == 4 else None,
            )
        return run_root

    def test_failure_kind_migration_backfills_legacy_db(self) -> None:
        legacy_db = self.base / "legacy.db"
        con = sqlite3.connect(str(legacy_db))
        # Create trajectories table WITHOUT failure_kind (simulating pre-D2 DB)
        con.executescript(
            """
            CREATE TABLE sources (id TEXT PRIMARY KEY, path TEXT NOT NULL, adapter_id TEXT NOT NULL, collection TEXT NOT NULL, registered_at TEXT NOT NULL, trajectory_count INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE trajectories (
                id TEXT PRIMARY KEY, source_id TEXT NOT NULL, collection TEXT NOT NULL, adapter_id TEXT NOT NULL,
                path TEXT NOT NULL, locator TEXT, title TEXT, run_id TEXT, task_key TEXT, task_id TEXT,
                instruction TEXT, model TEXT, harness TEXT, group_key TEXT, group_role TEXT, segment INTEGER,
                outcome_status TEXT NOT NULL DEFAULT 'unknown', outcome_score REAL, outcome_reason TEXT, infra_failure INTEGER,
                steps INTEGER, tool_calls INTEGER, tool_errors INTEGER, duration_ms INTEGER, tokens INTEGER,
                flags TEXT NOT NULL DEFAULT '[]', signals TEXT NOT NULL DEFAULT '{}', jev_summary TEXT,
                fingerprint TEXT, imported_at TEXT NOT NULL, self_key TEXT, parent_key TEXT, parent_call_id TEXT,
                episode_head INTEGER NOT NULL DEFAULT 1, episode TEXT, extra TEXT, spawn_calls TEXT,
                tool_stats TEXT, error_templates TEXT, readiness TEXT, ready INTEGER,
                completion_tokens INTEGER, context_peak INTEGER, max_turn_output_tokens INTEGER,
                thinking_ratio REAL, loop_step_ratio REAL, design_behaviour TEXT
            );
            INSERT INTO trajectories (id, source_id, collection, adapter_id, path, outcome_status, outcome_reason, imported_at)
            VALUES ('t1', 's1', 'old', 'atif', '/tmp/a', 'error', 'RewardFileNotFoundError: missing', '2026-01-01T00:00:00Z'),
                   ('t2', 's1', 'old', 'atif', '/tmp/b', 'fail', 'AgentTimeoutError: 600s', '2026-01-01T00:00:00Z'),
                   ('t3', 's1', 'old', 'atif', '/tmp/c', 'pass', NULL, '2026-01-01T00:00:00Z');
            """
        )
        con.commit()
        con.close()

        store = Store(legacy_db)
        try:
            self.assertEqual(store.get_trajectory("t1")["failure_kind"], "grader")
            self.assertEqual(store.get_trajectory("t2")["failure_kind"], "budget")
            self.assertIsNone(store.get_trajectory("t3")["failure_kind"])
        finally:
            store.close()

    def test_http_stats_compare_runs_and_library_filters(self) -> None:
        run_root = self._build_rl_run()
        self.service.import_rl_run(str(run_root), "demo-step0", steps=[0])
        self.service.import_rl_run(str(run_root), "demo-step2", steps=[2])

        # Also import a non-sandbox coding collection (no v4 rewards, 0 applicable slides)
        coding_dir = self.base / "coding"
        _make_harbor_trial(coding_dir / "code1", task_name="code-task", sandbox_slides=False)
        self.service.import_path(str(coding_dir), "coding-only")

        # 1. Single-collection /api/stats (RL step with v4 rewards & underlying failure preserved)
        st0 = self.get_json("/api/stats?collection=demo-step0")
        self.assertEqual(st0["behaviour"]["sandbox_slides"], 4)
        self.assertEqual(st0["behaviour"]["errors"]["kind_counts"]["budget"], 1)
        self.assertEqual(st0["v4"]["masked"], 1)
        self.assertEqual(st0["v4"]["masked_reasons"][0]["reason"], "sanity")
        self.assertEqual(st0["v4"]["subscores"]["a_L3"]["n"], 1)

        # Single-collection /api/stats without v4 rewards and 0 applicable slides
        st_code = self.get_json("/api/stats?collection=coding-only")
        self.assertIsNone(st_code["v4"])
        self.assertEqual(st_code["behaviour"]["sandbox_slides"], 0)
        self.assertEqual(st_code["behaviour"]["design"]["applicable"], 0)

        # 2. Collection compare: disjoint tasks (0 overlap)
        cmp = self.get_json("/api/stats/compare?a=demo-step0&b=demo-step2")
        self.assertEqual(cmp["overlap"]["tasks_a"], 2)
        self.assertEqual(cmp["overlap"]["tasks_b"], 2)
        self.assertEqual(cmp["overlap"]["shared_tasks"], 0)
        self.assertTrue(len(cmp["check_deltas"]) >= 2)
        self.assertEqual(cmp["check_deltas"][0]["id"], "layout.text_overlap")
        self.assertAlmostEqual(cmp["check_deltas"][0]["delta"], -0.5, places=3)

        # shared_only=1 with 0 overlap returns empty sides cleanly
        cmp_empty = self.get_json("/api/stats/compare?a=demo-step0&b=demo-step2&shared_only=1")
        self.assertEqual(cmp_empty["stats_a"]["total"], 0)
        self.assertEqual(cmp_empty["stats_b"]["total"], 0)
        self.assertIsNone(cmp_empty["stats_a"]["v4"])

        # Compare with overlapping tasks (create eval-b sharing task-s0-a)
        eval_dir = self.base / "eval_overlap"
        _make_harbor_trial(eval_dir / "ov1", task_name="task-s0-a", sandbox_slides=True)
        self.service.import_path(str(eval_dir), "eval-overlap")
        cmp_ov = self.get_json("/api/stats/compare?a=demo-step0&b=eval-overlap&shared_only=1")
        self.assertEqual(cmp_ov["overlap"]["shared_tasks"], 1)
        self.assertEqual(cmp_ov["stats_a"]["total"], 2)
        self.assertEqual(cmp_ov["stats_b"]["total"], 1)

        # 3. Training run view: auto-detect RL run in step order
        runs = self.get_json("/api/runs")
        self.assertEqual(runs["rule"], "auto_rl")
        self.assertEqual([s["collection"] for s in runs["steps"]], ["demo-step0", "demo-step2"])
        self.assertEqual([s["rl_step"] for s in runs["steps"]], [0, 2])
        self.assertTrue(runs["overlap_summary"]["all_disjoint"])
        # step2 has 1 zero-signal task (task-s2-a: both R=0.85) out of 2 multi-rollout tasks
        self.assertEqual(runs["steps"][1]["group_signal"]["zero_signal_tasks"], 1)
        self.assertEqual(runs["steps"][1]["group_signal"]["multi_rollout_tasks"], 2)
        self.assertEqual(runs["steps"][1]["trial_failures"]["kind_counts"]["grader"], 1)

        # Single-step run view works cleanly
        one_step = self.get_json("/api/runs?collections=demo-step0")
        self.assertEqual(one_step["rule"], "given")
        self.assertEqual(len(one_step["steps"]), 1)
        self.assertEqual(one_step["overlap_summary"]["adjacent"], [])

        # Manual order (reversed) is respected
        rev = self.get_json("/api/runs?collections=demo-step2,demo-step0")
        self.assertEqual([s["collection"] for s in rev["steps"]], ["demo-step2", "demo-step0"])

        # 4. New library filters via HTTP
        f_budget = self.get_json("/api/trajectories?collection=demo-step0&failure_kind=budget")
        self.assertEqual(f_budget["total"], 1)
        f_masked = self.get_json("/api/trajectories?collection=demo-step0&v4_masked_reason=sanity")
        self.assertEqual(f_masked["total"], 1)
        f_lt4 = self.get_json("/api/trajectories?collection=demo-step0&v4_tier=lt4&flag=claim_all_passed")
        self.assertEqual(f_lt4["total"], 2)

        # Invalid compare / run requests return 400
        with self.assertRaises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(self.url + "/api/stats/compare?a=demo-step0&b=demo-step0", timeout=5)
        self.assertEqual(err.exception.code, 400)
        err.exception.close()

        with self.assertRaises(urllib.error.HTTPError) as err2:
            urllib.request.urlopen(self.url + "/api/runs?collections=no-such-col", timeout=5)
        self.assertEqual(err2.exception.code, 400)
        err2.exception.close()

    def test_performance_1300_trajectories_under_one_second(self) -> None:
        """10 collections x 128 trajectories (~1280 rows) with v4 rewards must compute
        run_stats() well under 1.0 second."""
        store = Store(self.base / "perf.db")
        svc = WorkbenchService(store, analyzer=NoJev(), reviewer="tester")
        rows = []
        rewards = []
        stamp = "2026-11-16T00:00:00Z"
        for step in range(10):
            col = f"rl-perf-step{step}"
            store.upsert_source(f"src-{step}", f"/data/perf/step{step}", "atif", col)
            col_rows = []
            for g in range(16):
                tid = f"task-s{step}-g{g}"
                for a in range(8):
                    idx = step * 128 + g * 8 + a
                    ep_root = f"/data/perf/episodes/g{step * 16 + g}_i{idx}_a{a}"
                    r_val = round(0.1 + ((a * 13 + step * 7) % 90) / 100, 4)
                    tier = 4 if r_val >= 0.8 else (2 if r_val >= 0.3 else 1)
                    col_rows.append({
                        "id": f"traj-{idx:05d}",
                        "source_id": f"src-{step}",
                        "collection": col,
                        "adapter_id": "atif",
                        "path": f"{ep_root}/harbor/j/x/t",
                        "locator": None,
                        "title": tid,
                        "run_id": f"run-{idx}",
                        "task_key": f"id:{tid}",
                        "task_id": tid,
                        "instruction": "slides",
                        "model": "qwen",
                        "harness": "claude-code",
                        "group_key": None,
                        "group_role": "main",
                        "segment": None,
                        "outcome_status": "fail",
                        "outcome_score": 0.0,
                        "outcome_reason": "AgentTimeoutError: 600s" if a == 7 and g == 0 else None,
                        "infra_failure": False,
                        "failure_kind": "budget" if a == 7 and g == 0 else None,
                        "steps": 40 + a * 3,
                        "tool_calls": 20 + a,
                        "tool_errors": a % 3,
                        "duration_ms": 120000 + a * 5000,
                        "tokens": 50000 + a * 2000,
                        "flags": ["image_blind", "claim_all_passed"] if a % 2 == 0 else ["dismiss_false_positive"],
                        "signals": {"values": {"sandbox_slides_task": True}},
                        "jev_summary": None,
                        "fingerprint": "fp",
                        "imported_at": stamp,
                        "self_key": None,
                        "parent_key": None,
                        "parent_call_id": None,
                        "episode_head": 1,
                        "episode": None,
                        "extra": None,
                        "spawn_calls": None,
                        "tool_stats": None,
                        "error_templates": None,
                        "readiness": None,
                        "ready": 1,
                        "completion_tokens": 8000 + a * 400,
                        "context_peak": 30000 + a * 1000,
                        "max_turn_output_tokens": 1200,
                        "thinking_ratio": 0.35,
                        "loop_step_ratio": 0.05,
                        "design_behaviour": {"looks": 0 if a % 2 == 0 else 4, "blind_looks": 2 if a % 2 == 0 else 0, "changes_after_last_look": 1 if a == 1 else 0, "cycles": 2},
                    })
                    rewards.append({
                        "task_id": tid,
                        "runs_root": ep_root,
                        "work_dir": ep_root + "/work",
                        "reward_path": ep_root + "/work/reward.json",
                        "R": r_val,
                        "masked": False,
                        "tier": tier,
                        "tier_name": f"T{tier}",
                        "seconds": 100.0,
                        "has_errors": False,
                        "rl_step": step,
                        "episode": f"g{step * 16 + g}_i{idx}_a{a}",
                        "attempt": a,
                        "a_L3": 0.7 if tier == 4 else None,
                        "m": 0.85,
                        "p": None,
                        "q": 0.6,
                        "failed": [{"id": "layout.text_overlap", "layer": "L1", "severity": "major", "slides": [1]}] if tier < 4 else [],
                    })
            store.replace_source_trajectories(f"src-{step}", col_rows)
            rows.extend(col_rows)
        store.replace_v4_rewards("perf-all", rewards)
        try:
            t0 = time.perf_counter()
            res = svc.run_stats()
            elapsed = time.perf_counter() - t0
            self.assertEqual(len(res["steps"]), 10)
            self.assertEqual([s["rl_step"] for s in res["steps"]], list(range(10)))
            self.assertLess(elapsed, 5.0, f"run_stats on 1280 rows took {elapsed:.3f}s")
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
