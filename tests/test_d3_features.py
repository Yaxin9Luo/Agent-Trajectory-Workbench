from __future__ import annotations

import json
import math
import os
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from trajectory_workbench import practice, v4_reward
from trajectory_workbench.__main__ import build_parser
from trajectory_workbench.adapters.atif import AtifAdapter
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
    steps_count: int = 3,
    total_prompt_tokens: int = 8000,
    total_completion_tokens: int = 2000,
    sandbox_slides: bool = True,
    write_deliverable: bool = True,
    claim_passed: bool = False,
    output_truncated: bool = False,
    exception_type: str | None = None,
    exception_message: str = "",
    verifier_reward: float | None = 1.0,
) -> Path:
    agent_dir = trial_dir / "agent"
    agent_dir.mkdir(parents=True, exist_ok=True)
    instruction = (
        f"Create an HTML presentation for {task_name} saved to /workspace/output/slides.html."
        if sandbox_slides
        else f"Fix bug for {task_name}."
    )
    steps: list[dict] = [
        {"step_id": 1, "source": "user", "timestamp": "2026-11-16T00:00:00Z", "message": instruction},
    ]
    for idx in range(2, max(2, steps_count) + 1):
        is_last = idx == max(2, steps_count)
        step: dict = {
            "step_id": idx,
            "source": "agent",
            "timestamp": f"2026-11-16T00:{idx:02d}:00Z",
            "reasoning_content": "Working on task.",
            "message": "All checks passed and verified." if (is_last and claim_passed) else f"Step {idx}",
            "metrics": {"prompt_tokens": total_prompt_tokens, "completion_tokens": total_completion_tokens},
        }
        if is_last and output_truncated:
            step["extra"] = {"stop_reason": "max_tokens"}
        if idx == 2 and write_deliverable and sandbox_slides:
            step["tool_calls"] = [
                {
                    "tool_call_id": "c1",
                    "function_name": "Write",
                    "arguments": {
                        "file_path": "/workspace/output/slides.html",
                        "content": "<html><body><h1>Deck</h1></body></html>",
                    },
                }
            ]
            step["observation"] = {"results": [{"source_call_id": "c1", "content": "ok"}]}
        steps.append(step)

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
    tier_name: str | None = None,
    scorer: str = "2026-11-10.21",
    masked: bool = False,
    failed_stage: str | None = None,
    unknown: list | None = None,
    failed: list | None = None,
) -> Path:
    work_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "R": None if masked else r_value,
        "masked": masked,
        "tier": tier,
        "tier_name": tier_name,
        "scorer": scorer,
        "seconds": 30.0,
        "timing": {},
        "failed_stage": failed_stage,
        "unknown": unknown or [],
        "ledger": failed or [],
    }
    p = work_dir / "reward.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    return p


class TopTierScorerTest(unittest.TestCase):
    """Requirement 5: unified top-tier judgment for 0-4 (.21) and 0-3 (.32) scorers."""

    def test_unit_is_top_tier_and_status(self) -> None:
        # Legacy 0-4 (.21)
        self.assertTrue(v4_reward.is_top_tier({"R": 0.9, "tier": 4, "tier_name": "pass", "scorer": "2026-11-10.21"}))
        self.assertFalse(v4_reward.is_top_tier({"R": 0.55, "tier": 3, "tier_name": "L2 severe", "scorer": "2026-11-10.21"}))
        self.assertFalse(v4_reward.is_top_tier({"R": 0.55, "tier": 3}))
        self.assertTrue(v4_reward.is_top_tier({"R": 0.8, "tier": 4}))
        self.assertEqual(v4_reward.status({"R": 0.55, "tier": 3, "scorer": "2026-11-10.21"}), "fail")
        # New 0-3 (.32)
        self.assertEqual(v4_reward.top_tier_for_scorer("2026-11-10.32"), 3)
        self.assertEqual(v4_reward.top_tier_for_scorer("2026-11-10.21"), 4)
        self.assertTrue(v4_reward.is_top_tier({"R": 0.85, "tier": 3, "tier_name": "pass", "scorer": "2026-11-10.32"}))
        self.assertTrue(v4_reward.is_top_tier({"R": 0.85, "tier": 3, "scorer": "2026-11-10.32"}))
        self.assertTrue(v4_reward.is_top_tier({"R": 0.85, "tier": 3, "tier_name": "pass"}))
        self.assertFalse(v4_reward.is_top_tier({"R": 0.35, "tier": 2, "tier_name": "L1 major", "scorer": "2026-11-10.32"}))
        self.assertEqual(v4_reward.status({"R": 0.85, "tier": 3, "tier_name": "pass", "scorer": "2026-11-10.32"}), "pass")
        self.assertEqual(v4_reward.status({"R": 0.35, "tier": 2, "tier_name": "L1 major", "scorer": "2026-11-10.32"}), "fail")
        # Masked is NEVER top tier even if tier_name == "pass"
        self.assertFalse(v4_reward.is_top_tier({"R": None, "masked": True, "tier": 3, "tier_name": "pass", "scorer": "2026-11-10.32"}))
        self.assertEqual(v4_reward.status({"R": None, "masked": True, "tier": 3, "tier_name": "pass", "scorer": "2026-11-10.32"}), "unknown")

    def test_mixed_32_and_21_collections_over_http(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            db_path = base / "index.db"
            store = Store(db_path)
            svc = WorkbenchService(store, analyzer=NoJev(), reviewer="tester")
            server = create_server("127.0.0.1", 0, db_path, service=svc)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = f"http://127.0.0.1:{server.server_port}"
            try:
                # Collection A: .32 scorer (0-3, tier 3 = pass)
                run32 = base / "run32"
                specs32 = [
                    ("g0_i0_a1", "task-1", 0.90, 3, "pass", False),
                    ("g0_i1_a2", "task-1", 0.30, 2, "L1 major", False),
                    ("g1_i0_a1", "task-2", 0.80, 3, "pass", False),
                    ("g1_i1_a2", "task-2", None, 3, "pass", True),
                ]
                for ep, tid, r_val, tier, tname, masked in specs32:
                    tr = run32 / "episodes" / ep / "harbor" / "j" / "u" / f"{tid}_t"
                    _make_harbor_trial(tr, task_name=tid, claim_passed=True)
                    _write_reward(tr / "verifier" / "work", r_value=r_val, tier=tier, tier_name=tname, scorer="2026-11-10.32", masked=masked)
                svc.import_rl_run(str(run32), "step-32", steps=[0])

                # Collection B: .21 scorer (0-4, tier 3 = L2 severe = fail, tier 4 = pass)
                run21 = base / "run21"
                specs21 = [
                    ("g0_i0_a1", "task-1", 0.92, 4, "pass", False),
                    ("g0_i1_a2", "task-1", 0.55, 3, "L2 severe", False),
                ]
                for ep, tid, r_val, tier, tname, masked in specs21:
                    tr = run21 / "episodes" / ep / "harbor" / "j" / "u" / f"{tid}_t"
                    _make_harbor_trial(tr, task_name=tid, claim_passed=True)
                    _write_reward(tr / "verifier" / "work", r_value=r_val, tier=tier, tier_name=tname, scorer="2026-11-10.21", masked=masked)
                svc.import_rl_run(str(run21), "step-21", steps=[0])

                def get(path: str) -> dict:
                    with urllib.request.urlopen(url + path, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        return json.loads(resp.read())

                # 1. Pure .32 stats
                st32 = get("/api/stats?collection=step-32")
                self.assertEqual(st32["v4"]["statuses"], {"pass": 2, "fail": 1, "unknown": 1})
                self.assertEqual(st32["v4"]["max_tier"], 3)
                self.assertEqual(st32["outcomes"], {"pass": 2, "fail": 1, "unknown": 1})
                # claim_all_passed cross item: only the 1 tier-2 deck is below top tier (not the 2 tier-3 pass decks!)
                cross = next(c for c in st32["behaviour"]["cross_items"] if c["key"] == "claim_passed_below_top")
                self.assertEqual((cross["hits"], cross["applicable"]), (1, 3))
                self.assertEqual(st32["behaviour"]["length"]["top_tier"]["episodes"], 2)
                self.assertEqual(st32["behaviour"]["length"]["below_top"]["episodes"], 1)

                # 2. Pure .21 stats (legacy unchanged: tier 3 L2 severe is fail, tier 4 pass is pass)
                st21 = get("/api/stats?collection=step-21")
                self.assertEqual(st21["v4"]["statuses"], {"pass": 1, "fail": 1, "unknown": 0})
                self.assertEqual(st21["v4"]["max_tier"], 4)

                # 3. Library filters on .32 and on mixed all-collections
                self.assertEqual(get("/api/trajectories?collection=step-32&v4_tier=top")["total"], 2)
                self.assertEqual(get("/api/trajectories?collection=step-32&v4_tier=not_top")["total"], 1)
                self.assertEqual(get("/api/trajectories?collection=step-32&outcome=pass")["total"], 2)
                self.assertEqual(get("/api/trajectories?collection=step-21&v4_tier=top")["total"], 1)
                self.assertEqual(get("/api/trajectories?collection=step-21&v4_tier=not_top")["total"], 1)
                # Mixed view: 2 top in step-32 + 1 top in step-21 = 3 top; 1 below in each = 2 not_top
                self.assertEqual(get("/api/trajectories?v4_tier=top")["total"], 3)
                self.assertEqual(get("/api/trajectories?v4_tier=not_top")["total"], 2)

                # 4. Runs view mixing both collections computes each collection's top_tier accurately
                runs = get("/api/runs?collections=step-21,step-32")
                by_col = {s["collection"]: s["v4"] for s in runs["steps"]}
                self.assertEqual((by_col["step-21"]["top_tier"], by_col["step-21"]["scored"]), (1, 2))
                self.assertEqual((by_col["step-32"]["top_tier"], by_col["step-32"]["scored"]), (2, 3))

                # 5. Matrix mixing both collections
                mat = get("/api/matrix?collections=step-21,step-32")
                col_by_name = {c["name"]: c for c in mat["collections"]}
                self.assertEqual(col_by_name["step-21"]["top_tier"], 1)
                self.assertEqual(col_by_name["step-32"]["top_tier"], 2)

                # 6. Groups view on .32
                grp32 = get("/api/groups?collection=step-32")
                self.assertEqual(grp32["summary"]["total_top_tier"], 2)
            finally:
                server.shutdown()
                server.server_close()
                store.close()
                thread.join(timeout=2)


class GroupsRelatedQueueHttpTest(unittest.TestCase):
    """Requirements 1, 2, 3: Task groups view, reader related attempts, and daily queue."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name).resolve()
        self.db_path = self.base / "index.db"
        self.store = Store(self.db_path)
        self.service = WorkbenchService(self.store, analyzer=NoJev(), reviewer="tester")
        self.server = create_server("127.0.0.1", 0, self.db_path, service=self.service)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.store.close()
        self.thread.join(timeout=2)
        self.temp.cleanup()

    def get_json(self, path: str) -> dict:
        with urllib.request.urlopen(self.url + path, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read())

    def test_groups_and_related_attempts(self) -> None:
        run_root = self.base / "rl_run"
        # Task A: 3 rollouts with R 0.90 (T4), 0.30 (T2), masked -> spread 0.60, std 0.30, has signal
        # Task B: 2 rollouts with identical R 0.40, 0.40 -> zero signal (same_r)
        # Task C: 2 rollouts both masked -> zero signal (all_masked)
        specs = [
            ("g0_i0_a1", "task-a", 0.30, 2, "L1 major", False, 10),
            ("g0_i1_a2", "task-a", 0.90, 4, "pass", False, 20),
            ("g0_i2_a3", "task-a", None, None, None, True, 8),
            ("g1_i0_a1", "task-b", 0.40, 2, "L1 major", False, 12),
            ("g1_i1_a2", "task-b", 0.40, 2, "L1 major", False, 14),
            ("g2_i0_a1", "task-c", None, None, None, True, 6),
            ("g2_i1_a2", "task-c", None, None, None, True, 7),
        ]
        for ep, tid, r_val, tier, tname, masked, steps_n in specs:
            tr = run_root / "episodes" / ep / "harbor" / "j" / "u" / f"{tid}_t"
            _make_harbor_trial(tr, task_name=tid, steps_count=steps_n)
            _write_reward(tr / "verifier" / "work", r_value=r_val, tier=tier, tier_name=tname, masked=masked, failed_stage="sanity" if masked else None)
        self.service.import_rl_run(str(run_root), "rl-s0", steps=[0])

        # Also add task-a in another collection to verify same-collection-first ordering in _related()
        other_root = self.base / "other_run"
        tr_other = other_root / "episodes" / "g0_i0_a1" / "harbor" / "j" / "u" / "task-a_t"
        _make_harbor_trial(tr_other, task_name="task-a", steps_count=15)
        _write_reward(tr_other / "verifier" / "work", r_value=0.99, tier=4, tier_name="pass")
        self.service.import_rl_run(str(other_root), "rl-other", steps=[0])

        # 1. /api/groups checks
        grp = self.get_json("/api/groups?collection=rl-s0&sort=spread")
        self.assertFalse(grp["single_rollout_only"])
        self.assertEqual(grp["summary"]["multi_rollout_tasks"], 3)
        self.assertEqual(grp["summary"]["zero_signal_tasks"], 2)
        self.assertEqual(grp["summary"]["zero_signal_all_masked"], 1)
        self.assertEqual(grp["summary"]["zero_signal_same_r"], 1)
        # Must match group_signal_stats in /api/stats identically
        st = self.get_json("/api/stats?collection=rl-s0")
        gs = st["behaviour"]["group_signal"]
        for key in ("tasks", "multi_rollout_tasks", "zero_signal_tasks", "zero_signal_all_masked", "zero_signal_same_r", "zero_signal_share"):
            self.assertEqual(grp["summary"][key], gs[key])

        # Sorted by spread desc: task-a (0.6) -> task-b (0.0) -> task-c (None)
        self.assertEqual([g["task_id"] for g in grp["groups"]], ["task-a", "task-b", "task-c"])
        ga, gb, gc = grp["groups"]
        self.assertAlmostEqual(ga["r_mean"], 0.6, places=4)
        self.assertAlmostEqual(ga["r_std"], 0.3, places=4)
        self.assertAlmostEqual(ga["r_spread"], 0.6, places=4)
        self.assertEqual((ga["rollout_count"], ga["scored_count"], ga["masked_count"], ga["top_tier_count"]), (3, 2, 1, 1))
        self.assertIsNone(ga["zero_signal"])
        self.assertEqual([r["rollout_name"] for r in ga["rollouts"]], ["g0_i1_a2", "g0_i0_a1", "g0_i2_a3"])
        self.assertEqual(ga["pair_high_low"], [ga["rollouts"][0]["id"], ga["rollouts"][1]["id"]])
        self.assertEqual(gb["zero_signal"], "same_r")
        self.assertEqual(gc["zero_signal"], "all_masked")
        self.assertIsNone(gc["pair_high_low"])

        # zero_signal=1 filter
        zf = self.get_json("/api/groups?collection=rl-s0&zero_signal=1&sort=title")
        self.assertEqual([g["task_id"] for g in zf["groups"]], ["task-b", "task-c"])

        # Single-rollout (eval) collection must NOT mark groups as zero-signal
        eval_dir = self.base / "eval_single"
        _make_harbor_trial(eval_dir / "e1", task_name="eval-1")
        _make_harbor_trial(eval_dir / "e2", task_name="eval-2")
        self.service.import_path(str(eval_dir), "eval-fixed")
        grp_eval = self.get_json("/api/groups?collection=eval-fixed")
        self.assertTrue(grp_eval["single_rollout_only"])
        self.assertTrue(all(g["zero_signal"] is None for g in grp_eval["groups"]))

        # 2. Reader _related() checks on g0_i0_a1 (task-a in rl-s0)
        low_id = ga["rollouts"][1]["id"]
        detail = self.get_json(f"/api/trajectories/{low_id}")
        rel = detail["same_task"]
        # Same-collection items come first (g0_i1_a2 R=0.90, then g0_i2_a3 masked), THEN other collection (R=0.99)!
        self.assertEqual([(r["collection"], r["rollout_name"]) for r in rel], [
            ("rl-s0", "g0_i1_a2"),
            ("rl-s0", "g0_i2_a3"),
            ("rl-other", "g0_i0_a1"),
        ])
        self.assertEqual((rel[0]["v4_tier"], rel[0]["v4_r"], rel[0]["v4_masked"]), (4, 0.9, False))
        self.assertTrue(rel[1]["v4_masked"])
        self.assertIsNone(rel[1]["v4_r"])
        self.assertTrue(rel[0]["same_collection"])
        self.assertFalse(rel[2]["same_collection"])

    def test_queue_uses_v4_status_and_new_buckets(self) -> None:
        """Regression test: service.queue() must judge pass/fail by v4 reward, not verifier,
        and populate group_extremes, runtime_issue and length_outlier buckets."""
        run_root = self.base / "rl_queue"
        # All 12 trials have verifier_reward=1.0 ("pass"), so without v4 override, queue would
        # think every single rollout passed!
        specs = [
            # task-q1: 4 rollouts with wide R spread (0.95 pass vs 0.10 fail) + normal lengths
            ("g0_i0_a1", "task-q1", 0.95, 4, "pass", False, 20, 20000, True, False, None),
            ("g0_i1_a2", "task-q1", 0.10, 1, "L1 fatal", False, 22, 22000, True, False, None),
            ("g0_i2_a3", "task-q1", 0.50, 2, "L1 major", False, 24, 24000, True, False, None),
            ("g0_i3_a4", "task-q1", None, None, None, True, 20, 20000, True, False, None),  # masked -> runtime_issue
            # task-q2: timeout, output_truncated, no_deliverable, and extreme length outliers (below top tier)
            ("g1_i0_a1", "task-q2", 0.20, 1, "L1 fatal", False, 18, 18000, True, False, "AgentTimeoutError"),
            ("g1_i1_a2", "task-q2", 0.25, 2, "L1 major", False, 20, 20000, True, True, None),  # output_truncated
            ("g1_i2_a3", "task-q2", 0.05, 0, "L0 invalid", False, 19, 19000, False, False, None),  # no_deliverable
            ("g1_i3_a4", "task-q2", 0.30, 2, "L1 major", False, 2, 2000, True, False, None),  # < P10 short outlier
            ("g1_i4_a5", "task-q2", 0.32, 2, "L1 major", False, 60, 120000, True, False, None),  # > P90 long outlier
            # Extra normal pass/fail rows so P10/P90 have >= 10 samples
            ("g2_i0_a1", "task-q3", 0.88, 4, "pass", False, 21, 21000, True, False, None),
            ("g2_i1_a2", "task-q3", 0.35, 2, "L1 major", False, 23, 23000, True, False, None),
            ("g2_i2_a3", "task-q3", 0.91, 4, "pass", False, 58, 110000, True, False, None),  # top tier -> NOT length_outlier
        ]
        for ep, tid, r_val, tier, tname, masked, steps_n, tok, has_deliv, trunc, exc in specs:
            tr = run_root / "episodes" / ep / "harbor" / "j" / "u" / f"{tid}_t"
            _make_harbor_trial(
                tr,
                task_name=tid,
                steps_count=steps_n,
                total_prompt_tokens=tok,
                write_deliverable=has_deliv,
                output_truncated=trunc,
                exception_type=exc,
                exception_message="timed out" if exc else "",
                verifier_reward=1.0,
            )
            _write_reward(
                tr / "verifier" / "work",
                r_value=r_val,
                tier=tier,
                tier_name=tname,
                masked=masked,
                failed_stage="sanity" if masked else None,
            )
        self.service.import_rl_run(str(run_root), "rl-q", steps=[0])

        q = self.get_json("/api/queue?collection=rl-q&date=2026-11-20&size=20")
        items = q["items"]
        by_bucket: dict[str, list[dict]] = {}
        for item in items:
            by_bucket.setdefault(item["bucket"], []).append(item)

        # v4 status applied (not verifier pass=1.0!)
        for item in items:
            traj = item["trajectory"]
            if traj.get("v4_masked"):
                self.assertEqual(traj["outcome_status"], "unknown")
            elif traj.get("v4_is_top"):
                self.assertEqual(traj["outcome_status"], "pass")
            elif traj.get("v4_label"):
                self.assertEqual(traj["outcome_status"], "fail")

        # All 3 new buckets populated
        self.assertIn("group_extremes", by_bucket)
        self.assertEqual(len(by_bucket["group_extremes"]), 2)
        ge_ids = {it["trajectory"]["id"] for it in by_bucket["group_extremes"]}
        self.assertTrue(all(it["pair_with"] in ge_ids for it in by_bucket["group_extremes"]))

        self.assertIn("runtime_issue", by_bucket)
        self.assertGreaterEqual(len(by_bucket["runtime_issue"]), 2)

        self.assertIn("length_outlier", by_bucket)
        # No top-tier pass can appear in length_outlier
        for it in by_bucket["length_outlier"]:
            self.assertFalse(it["trajectory"].get("v4_is_top"))
            self.assertNotEqual(it["trajectory"]["outcome_status"], "pass")


class Verl910CImportAndSilentDropTest(unittest.TestCase):
    """Requirement 6: verl 910C timestamp-batched RL import + silent drop reproduction & fix."""

    def _make_verl_episode(
        self,
        episodes_dir: Path,
        name: str,
        *,
        brief: str,
        mtime: float,
        r_value: float = 0.8,
        tier: int = 3,
        tier_name: str = "pass",
        scorer: str = "2026-11-10.32",
        finished: bool = True,
        reward_in_verifier: bool = True,
        corrupt_atif: bool = False,
    ) -> Path:
        ep = episodes_dir / name
        ep.mkdir(parents=True, exist_ok=True)
        trial = ep / "harbor" / f"{brief}_job" / "uuid-1" / f"{brief}__trial"
        _make_harbor_trial(trial, task_name=brief)
        if corrupt_atif:
            # Valid JSON, NOT valid ATIF -> used to be silently dropped with errors=[]!
            (trial / "agent" / "trajectory.json").write_text(json.dumps({"empty": True}), encoding="utf-8")
        req = ep / "request.json"
        req.write_text(json.dumps({"session": name, "brief": brief, "has_deck": True}), encoding="utf-8")
        os.utime(req, (mtime, mtime))
        if finished:
            summary = ep / "summary.json"
            summary.write_text(
                json.dumps({"session": name, "brief": brief, "R": r_value, "tier": tier, "reward_scorer": scorer}),
                encoding="utf-8",
            )
            os.utime(summary, (mtime, mtime))
            target = (trial / "verifier" / "work") if reward_in_verifier else ep
            rw_path = _write_reward(target, r_value=r_value, tier=tier, tier_name=tier_name, scorer=scorer)
            os.utime(rw_path, (mtime, mtime))
            if reward_in_verifier:
                ep_rw = ep / "reward.json"
                ep_rw.write_text(rw_path.read_text(encoding="utf-8"), encoding="utf-8")
                os.utime(ep_rw, (mtime, mtime))
        return ep

    def test_verl_910c_batching_unfinished_and_cli_args(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            run_root = base / "verl_910c_run"
            eps = run_root / "episodes"
            t0 = 1763255700.0  # 2025-11-16 09:15 UTC-ish anchor
            # Batch 1 (first_step=2): 3 episodes within 10 minutes
            self._make_verl_episode(eps, "b16-edu-1950_a1_064b89", brief="b16-edu-1950", mtime=t0, r_value=0.9, tier=3)
            self._make_verl_episode(eps, "b16-edu-1950_a2_112233", brief="b16-edu-1950", mtime=t0 + 120, r_value=0.2, tier=1, tier_name="L1 fatal")
            self._make_verl_episode(eps, "q20k-50212_a1_d44398", brief="q20k-50212", mtime=t0 + 600, r_value=0.85, tier=3, reward_in_verifier=False)
            # Batch 2 (step 3): > 3600s later (4 hours gap)
            t1 = t0 + 4 * 3600
            self._make_verl_episode(eps, "q20k-60001_a1_abcdef", brief="q20k-60001", mtime=t1, r_value=0.75, tier=3)
            self._make_verl_episode(eps, "q20k-60001_a2_fedcba", brief="q20k-60001", mtime=t1 + 300, r_value=0.30, tier=2, tier_name="L1 major")
            # Unfinished episode (no summary.json / reward.json): must be counted in report, NOT imported
            self._make_verl_episode(eps, "q20k-99999_a1_999999", brief="q20k-99999", mtime=t1 + 600, finished=False)

            store = Store(base / "index.db")
            svc = WorkbenchService(store, analyzer=NoJev(), reviewer="tester")
            try:
                # Import batch 1 as step 2 (--first-step 2 --steps 2)
                rep2 = svc.import_rl_run(str(run_root), "verl-step2", steps=[2], gap_seconds=3600, first_step=2)
                self.assertEqual(rep2["layout"], "timestamp_batches")
                self.assertEqual(rep2["trajectories"], 3)
                self.assertEqual(rep2["rewards"], 3)
                self.assertEqual(rep2["matched_rewards"], 3)
                self.assertEqual(rep2["errors"], [])
                self.assertEqual(rep2["unfinished"], 1)
                self.assertEqual(rep2["unfinished_episodes"], ["q20k-99999_a1_999999"])
                self.assertEqual(len(rep2["batches"]), 2)
                self.assertEqual((rep2["batches"][0]["step"], rep2["batches"][0]["episodes"], rep2["batches"][0]["tasks"], rep2["batches"][0]["selected"]), (2, 3, 2, True))
                self.assertEqual((rep2["batches"][1]["step"], rep2["batches"][1]["episodes"], rep2["batches"][1]["tasks"], rep2["batches"][1]["selected"]), (3, 2, 1, False))

                # Import batch 2 as step 3
                rep3 = svc.import_rl_run(str(run_root), "verl-step3", steps=[3], gap_seconds=3600, first_step=2)
                self.assertEqual((rep3["trajectories"], rep3["rewards"], rep3["matched_rewards"]), (2, 2, 2))

                # Rollout names use the real episode directory names
                grp2 = svc.groups("verl-step2")
                rnames = {r["rollout_name"] for g in grp2["groups"] for r in g["rollouts"]}
                self.assertEqual(rnames, {"b16-edu-1950_a1_064b89", "b16-edu-1950_a2_112233", "q20k-50212_a1_d44398"})

                # Auto-detected by /api/runs in step order [2, 3]
                runs = svc.run_stats()
                self.assertEqual(runs["rule"], "auto_rl")
                self.assertEqual([(s["collection"], s["rl_step"]) for s in runs["steps"]], [("verl-step2", 2), ("verl-step3", 3)])

                # Custom gap_seconds (e.g. 500s splits batch 1 into two batches!)
                scan_tight = v4_reward.scan_rl_run(run_root, gap_seconds=200, first_step=1)
                self.assertEqual([b["step"] for b in scan_tight["batches"]], [1, 2, 3, 4])
            finally:
                store.close()

        # Verify CLI parser accepts --gap-seconds and --first-step
        args = build_parser().parse_args([
            "import-rl-run", "/tmp/run", "--collection", "s2", "--steps", "2", "--gap-seconds", "1800", "--first-step", "2"
        ])
        self.assertEqual((args.gap_seconds, args.first_step, args.steps), (1800.0, 2, "2"))

    def test_silent_drop_non_atif_trajectory_is_now_reported_in_errors(self) -> None:
        """Reproduces silent drop where valid JSON trajectory.json fails looks_like_atif:
        both import_rl_run and import_path must report it in `errors` instead of silently
        producing fewer trajectories with errors=[]."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            run_root = base / "drop_run"
            eps = run_root / "episodes"
            t0 = 1763255700.0
            self._make_verl_episode(eps, "t1_a1_111111", brief="t1", mtime=t0)
            self._make_verl_episode(eps, "t1_a2_222222", brief="t1", mtime=t0 + 10, corrupt_atif=True)

            store = Store(base / "index.db")
            svc = WorkbenchService(store, analyzer=NoJev(), reviewer="tester")
            try:
                rep_rl = svc.import_rl_run(str(run_root), "rl-drop")
                self.assertEqual(rep_rl["trajectories"], 1)
                self.assertTrue(any(e["task_id"] == "t1_a2_222222" and "0 trajectories" in e["error"] for e in rep_rl["errors"]))

                rep_path = svc.import_path(str(run_root), "path-drop")
                self.assertEqual(rep_path["trajectories"], 1)
                self.assertTrue(any("t1_a2_222222" in e["path"] and "0 trajectories" in e["error"] for e in rep_path["errors"]))
            finally:
                store.close()

    def test_atif_file_with_schema_version_after_4kb_is_detected(self) -> None:
        """Standalone trajectory.json (no result.json) whose keys are sorted so `agent`
        pushes `schema_version` past 4096 bytes must still be detected by AtifAdapter."""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "trajectory.json"
            doc = {
                "agent": {
                    "name": "claude-code",
                    "tool_definitions": [{"name": f"tool_{i}", "description": "x" * 200} for i in range(40)],
                },
                "schema_version": "ATIF-v1.5",
                "steps": [{"step_id": 1, "source": "user", "message": "hello"}],
            }
            raw = json.dumps(doc, sort_keys=True)
            self.assertGreater(raw.index('"schema_version"'), 4096)
            p.write_text(raw, encoding="utf-8")
            self.assertTrue(AtifAdapter().detect(p))


if __name__ == "__main__":
    unittest.main()
