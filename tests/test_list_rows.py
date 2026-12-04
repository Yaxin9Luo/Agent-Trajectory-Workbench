from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from trajectory_workbench.jev import STEP_VERSION
from trajectory_workbench.service import WorkbenchService
from trajectory_workbench.store import Store
from tests.fixtures import chat_sample, write_jsonl


class NoJev:
    def available(self) -> bool:
        return False


# What a row of /api/trajectories (and of /api/queue items and /api/search results) carries.
# The library, queue and search views read: id, title, run_id, task_id, collection, model,
# harness, adapter_id, duration_ms, steps, tokens, completion_tokens, thinking_ratio,
# tool_errors, flags, outcome_status, group_role, segment, group_key, episode, extra,
# readiness.issues, review_labels, reviewed_at, the v4_* fields (including v4_scorer and
# v4_is_top) and jev_summary.{final_claim, turning_candidates, claims_done_unverified}.
# A view that needs another field must add it here and in service._list_item, on purpose:
# a heavy field sent with every row of every page (the whole Jev summary, the instruction)
# is what made a 100-row page 275 KB.
LIST_ROW_KEYS = {
    "adapter_id", "collection", "completion_tokens", "context_peak", "design_behaviour", "duration_ms", "episode",
    "episode_head", "extra", "failure_kind", "flags", "group_key", "group_role", "harness", "id", "imported_at",
    "infra_failure", "jev_summary", "loop_step_ratio", "max_turn_output_tokens", "model", "outcome_reason",
    "outcome_score", "outcome_status", "parent_call_id", "parent_key", "path", "readiness", "ready", "review_labels",
    "review_status", "reviewed_at", "run_id", "segment", "self_key", "source_id", "steps", "task_id", "task_key",
    "thinking_ratio", "title", "tokens", "tool_calls", "tool_errors", "v4_errors", "v4_is_top", "v4_label",
    "v4_masked", "v4_r", "v4_scorer", "v4_seconds", "v4_status", "v4_tier", "v4_tier_name",
}
LIST_JEV_KEYS = {"final_claim", "turning_candidates", "claims_done_unverified"}


class ListRowTest(unittest.TestCase):
    def test_list_rows_carry_only_what_the_views_read(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            write_jsonl(base / "dialog.jsonl", [chat_sample("t-001_k3_attempt_01", "Build a deck " * 100)])
            service = WorkbenchService(Store(base / "index.db"), analyzer=NoJev(), reviewer="tester")
            service.import_path(str(base / "dialog.jsonl"), "S")
            trajectory_id = service.list_trajectories()["items"][0]["id"]
            flagged = {"ignores_error": list(range(1, 200, 2)), "notices_problem": list(range(2, 200, 2))}
            service.store.set_jev_summary(trajectory_id, {
                "version": STEP_VERSION, "flagged": flagged, "flag_counts": {k: len(v) for k, v in flagged.items()},
                "phase_counts": {"implement": 120}, "turning_candidates": [{"step": 3, "reasons": ["忽略报错"]}],
                "claims_done_unverified": [9], "final_claim": "complete", "consistency": "overclaim",
            })
            listed = service.list_trajectories()["items"][0]
            searched = service.search_steps("deck")["results"][0]["trajectory"]
            episodes = service.list_trajectories(episodes=True)["items"][0]
            queued = service.queue("S", "2026-01-01", 4)["items"]
            stored = service.store.get_trajectory(trajectory_id)["jev_summary"]
            service.store.close()

        self.assertEqual(set(listed), LIST_ROW_KEYS)
        self.assertEqual(set(episodes), LIST_ROW_KEYS)
        self.assertEqual(set(listed["jev_summary"]), LIST_JEV_KEYS)
        self.assertEqual(listed["jev_summary"], {"final_claim": "complete", "turning_candidates": [{"step": 3, "reasons": ["忽略报错"]}], "claims_done_unverified": [9]})
        # Search results use the same row shape, without the review / v4 join.
        self.assertTrue(set(searched) <= LIST_ROW_KEYS, set(searched) - LIST_ROW_KEYS)
        self.assertTrue(queued)
        for qitem in queued:
            traj = qitem["trajectory"]
            self.assertNotIn("instruction_preview", traj)
            self.assertEqual(set(traj["jev_summary"]), LIST_JEV_KEYS)
        self.assertNotIn("flagged", json.dumps(listed))
        # Only the list row is trimmed: the index keeps the whole summary (statistics, the reader).
        self.assertEqual(stored["flagged"], flagged)

    def test_rows_without_a_jev_summary_keep_null(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            write_jsonl(base / "dialog.jsonl", [chat_sample("t-001_k3_attempt_01", "Build a deck")])
            service = WorkbenchService(Store(base / "index.db"), analyzer=NoJev(), reviewer="tester")
            service.import_path(str(base / "dialog.jsonl"), "S")
            item = service.list_trajectories()["items"][0]
            service.store.close()
        self.assertIsNone(item["jev_summary"])
        self.assertEqual(set(item), LIST_ROW_KEYS)


if __name__ == "__main__":
    unittest.main()
