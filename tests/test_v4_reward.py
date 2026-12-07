from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from trajectory_workbench import v4_reward
from trajectory_workbench.service import WorkbenchService
from trajectory_workbench.store import Store
from tests.fixtures import make_harbor_trial, write_json


class NoJev:
    def available(self) -> bool:
        return False


PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c63000100000500010d0a2db40000000049454e44ae426082"
)


def make_trial(root: Path, task: str) -> Path:
    trial = make_harbor_trial(root, 1.0)
    result = json.loads((trial / "result.json").read_text())
    result["task_name"] = task
    write_json(trial / "result.json", result)
    return trial


def make_scoring_root(root: Path) -> Path:
    """Synthetic scoring root: one tier-4 deck with a failed L1 item, one masked deck."""
    good = root / "work" / "deck-a"
    write_json(good / "reward.json", {
        "artifact_id": "deck-a", "rubric": "slides-v4", "scorer": "test", "slides": 2,
        "ledger": [
            {"layer": "L1", "id": "craft.text_overflow", "pass": False, "severity": "minor", "slides": [2],
             "evidence": {"note": "spills", "viewport": "1920x1080", "boxes": [{"box": [10, 20, 30, 40], "text": "x", "role": "target"}]}},
            {"layer": "L1", "id": "craft.ok", "pass": True, "severity": "major", "slides": [1]},
            {"layer": "L2", "id": "watch", "pass": False, "severity": "monitor", "slides": [1]},
        ],
        "derived": ["d.one"], "derived_items": [{"layer": "L3", "id": "d.one", "pass": False, "severity": "normal", "evidence": "plain"}],
        "unknown": [], "masked": False, "tier": 4, "tier_name": "clean", "m": 1.0, "a_L3": 0.5, "q": 0.9, "R": 0.75,
        "eval_total": 1, "seconds": 12.5, "timing": {"L0-L1": 5.0, "stages": {"render": 2.0}, "L2": 3.0, "L3": 4.0},
        "failed_stage": None, "deck_fault": None, "env": {"platform": "test"},
    })
    for slide in ("01", "02"):
        shot = good / "check" / "shots" / "deck-a" / "1920x1080" / f"{slide}.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        shot.write_bytes(PNG)
    write_json(good / "l3" / "score-raw.json", {"critique": "fine"})
    write_json(root / "work" / "deck-b" / "reward.json", {
        "artifact_id": "deck-b", "rubric": "slides-v4", "ledger": [], "masked": True, "tier": None, "R": None,
        "unknown": [{"reason": "render failed", "stage": "L0-L1", "error": "timeout"}],
        "failed_stage": "L0-L1", "timing": {"L0-L1": 60.0, "retried": True}, "seconds": 61.0,
    })
    write_json(root / "work" / "_cache" / "reward.json", {"artifact_id": "_cache"})
    (root / "secret.png").write_bytes(PNG)
    return root


class V4RewardTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name).resolve()
        self.service = WorkbenchService(Store(self.base / "index.db"), analyzer=NoJev(), reviewer="tester")
        self.runs = self.base / "runs"
        make_trial(self.runs / "deck-a__1", "deck-a")
        make_trial(self.runs / "deck-b__1", "deck-b")
        # Same task id, other runs root: must not match.
        make_trial(self.base / "other" / "deck-a__1", "deck-a")
        # Same prefix as a string but not a path prefix ("runs2" vs "runs").
        make_trial(self.base / "runs2" / "deck-a__1", "deck-a")
        self.score = make_scoring_root(self.base / "score")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def items(self, **filters):
        return self.service.list_trajectories(**filters)["items"]

    def by_path(self, items):
        return {Path(item["path"]).relative_to(self.base).as_posix(): item for item in items if item.get("group_role") in (None, "main")}

    def test_import_matches_by_task_id_and_path_prefix(self) -> None:
        self.service.import_path(str(self.runs), "Runs")
        self.service.import_path(str(self.base / "other"), "Other")
        self.service.import_path(str(self.base / "runs2"), "Runs2")
        report = self.service.import_v4_reward(str(self.score), "v1", str(self.runs) + "/")
        self.assertEqual((report["decks"], report["masked"], report["matched_decks"]), (2, 1, 2))
        rows = self.by_path(self.items(limit=100))
        self.assertEqual(rows["runs/deck-a__1"]["v4_r"], 0.75)
        self.assertEqual(rows["runs/deck-a__1"]["v4_tier"], 4)
        self.assertIsNone(rows["runs/deck-b__1"]["v4_r"])
        self.assertTrue(rows["runs/deck-b__1"]["v4_masked"])
        self.assertTrue(rows["runs/deck-b__1"]["v4_errors"])
        self.assertIsNone(rows["other/deck-a__1"]["v4_label"])
        self.assertIsNone(rows["runs2/deck-a__1"]["v4_label"])

        detail = self.service.get_trajectory(rows["runs/deck-a__1"]["id"])["v4_reward"]
        self.assertEqual([item["id"] for item in detail["failed"]], ["craft.text_overflow"])
        self.assertEqual([item["id"] for item in detail["derived_items"]], ["d.one"])
        self.assertEqual(detail["stills"]["1920x1080"], ["check/shots/deck-a/1920x1080/01.png", "check/shots/deck-a/1920x1080/02.png"])
        self.assertEqual(detail["critique"], "fine")
        self.assertEqual(detail["timing"]["L2"], 3.0)
        masked = self.service.get_trajectory(rows["runs/deck-b__1"]["id"])["v4_reward"]
        self.assertIsNone(masked["R"])
        self.assertTrue(masked["masked"])
        self.assertEqual(masked["unknown"][0]["reason"], "render failed")

    def test_namespaced_task_id_matches_the_bare_reward_id(self) -> None:
        # Harbor's task_name carries the benchmark namespace ("moh-slides/<task>"); the reward
        # folder is the bare task id. A different task that only ends in the same letters does not match.
        ns = self.base / "ns"
        make_trial(ns / "deck-a__1", "moh-slides/deck-a")
        make_trial(ns / "xdeck-a__1", "moh-slides/xdeck-a")
        self.service.import_path(str(ns), "Namespaced")
        report = self.service.import_v4_reward(str(self.score), "v1", str(ns))
        self.assertEqual(report["matched_decks"], 1)
        rows = self.by_path(self.items(limit=100))
        self.assertEqual(rows["ns/deck-a__1"]["v4_r"], 0.75)
        self.assertIsNone(rows["ns/xdeck-a__1"].get("v4_r"))

    def test_filters_and_sorting(self) -> None:
        self.service.import_path(str(self.runs), "Runs")
        self.service.import_v4_reward(str(self.score), "v1", str(self.runs))
        tasks = lambda items: [item["task_id"] for item in items if item.get("group_role") in (None, "main")]  # noqa: E731
        self.assertEqual(tasks(self.items(v4_tier="4")), ["deck-a"])
        self.assertEqual(tasks(self.items(v4_tier="masked")), ["deck-b"])
        self.assertEqual(tasks(self.items(v4_errors=True)), ["deck-b"])
        self.assertEqual(tasks(self.items(v4_errors=False)), ["deck-a"])
        self.assertEqual(tasks(self.items(v4_r_min=0.7, v4_r_max=0.8)), ["deck-a"])
        self.assertEqual(tasks(self.items(v4_r_min=0.9)), [])
        self.assertEqual(tasks(self.items(sort="v4_r"))[0], "deck-a")
        self.assertEqual(tasks(self.items(sort="v4_seconds"))[0], "deck-b")
        self.assertEqual(tasks(self.items(episodes=True, v4_tier="4")), ["deck-a"])

    def test_a_trajectory_with_a_reward_is_judged_by_the_reward(self) -> None:
        # The harness verifier passed both trials (reward 1.0); the v4 reward says deck-c
        # has a fatal defect and deck-b could not be scored.
        make_trial(self.runs / "deck-c__1", "deck-c")
        write_json(self.score / "work" / "deck-c" / "reward.json", {
            "artifact_id": "deck-c", "masked": False, "tier": 1, "tier_name": "L1 fatal", "R": 0.05, "slides": 3,
            "ledger": [
                {"layer": "L1", "id": "craft.text_overflow", "pass": False, "severity": "fatal", "slides": [1, 3]},
                {"layer": "L1", "id": "craft.text_overflow", "pass": False, "severity": "fatal", "slides": [2]},
                {"layer": "L1", "id": "delivery.small_text", "pass": False, "severity": "minor", "slides": [2]},
            ],
        })
        self.service.import_path(str(self.runs), "Runs")
        tasks = lambda items: sorted(item["task_id"] for item in items if item.get("group_role") in (None, "main"))  # noqa: E731
        self.assertEqual(tasks(self.items(outcome="pass")), ["deck-a", "deck-b", "deck-c"])
        self.service.import_v4_reward(str(self.score), "v1", str(self.runs))
        rows = {item["task_id"]: item for item in self.items()}
        self.assertEqual({task: row["v4_status"] for task, row in rows.items()}, {"deck-a": "pass", "deck-b": "unknown", "deck-c": "fail"})
        # Only the top tier counts as done: a tier-3 deck is not a pass.
        self.assertEqual([v4_reward.status({"R": r, "tier": tier}) for r, tier in ((0.7, 4), (0.45, 3), (0.2, 2), (0.05, 1), (0.0, 0))], ["pass", "fail", "fail", "fail", "fail"])
        self.assertEqual(tasks(self.items(outcome="pass")), ["deck-a"])
        self.assertEqual(tasks(self.items(outcome="fail")), ["deck-c"])
        self.assertEqual(tasks(self.items(episodes=True, outcome="unknown")), ["deck-b"])
        # Failed-check filter.
        self.assertEqual(tasks(self.items(v4_check="craft.text_overflow")), ["deck-a", "deck-c"])
        self.assertEqual(tasks(self.items(v4_check="delivery.small_text")), ["deck-c"])
        self.assertEqual(tasks(self.items(v4_check="no.such")), [])

        stats = self.service.stats("Runs")
        self.assertEqual(stats["outcomes"], {"pass": 1, "fail": 1, "unknown": 1})
        v4 = stats["v4"]
        self.assertEqual((v4["decks"], v4["scored"], v4["masked"], v4["clean"]), (3, 2, 1, 1))
        self.assertEqual(v4["statuses"], {"pass": 1, "fail": 1, "unknown": 1})
        self.assertEqual(v4["r_mean"], 0.4)
        self.assertEqual(v4["histogram"][0], 1)
        self.assertEqual(v4["histogram"][7], 1)
        overflow, small = v4["checks"]
        # One deck counts once however many slides the check failed on.
        self.assertEqual((overflow["id"], overflow["decks"], overflow["slides"], overflow["layer"]), ("craft.text_overflow", 2, 4, "L1"))
        self.assertEqual(overflow["severities"], {"minor": 1, "fatal": 1})
        self.assertEqual((overflow["r_with"], overflow["n_with"], overflow["r_without"], overflow["n_without"]), (0.4, 2, None, 0))
        self.assertEqual((small["id"], small["decks"], small["r_with"], small["r_without"]), ("delivery.small_text", 1, 0.05, 0.75))
        # No reward, no reward statistics, and the verifier's outcome stands.
        self.service.import_path(str(self.base / "other"), "Other")
        other = self.service.stats("Other")
        self.assertIsNone(other["v4"])
        self.assertEqual(other["outcomes"], {"pass": 1})

    def test_survives_trajectory_reimport_with_new_ids_and_is_idempotent(self) -> None:
        self.service.import_path(str(self.runs), "Runs")
        trajectory = self.by_path(self.items())["runs/deck-a__1"]
        self.service.save_review(trajectory["id"], {"human_status": "pass"})
        self.service.import_v4_reward(str(self.score), "v1", str(self.runs))
        # Another session removes the collection and re-imports it under a new name from
        # a moved copy: new ids, new collection, same task ids.
        self.service.store.remove_collection("Runs")
        moved = self.base / "runs-moved"
        self.runs.rename(moved)
        self.service.import_path(str(moved), "Runs renamed")
        self.assertIsNone(self.by_path(self.items())["runs-moved/deck-a__1"]["v4_label"])
        again = self.service.import_v4_reward(str(self.score), "v1", str(moved))
        self.assertEqual(again["replaced"], 2)
        fresh = self.by_path(self.items())["runs-moved/deck-a__1"]
        self.assertNotEqual(fresh["id"], trajectory["id"])
        self.assertEqual(fresh["v4_r"], 0.75)
        self.assertEqual(len(self.service.store.v4_labels()), 1)
        # A second label is its own import; re-importing v1 leaves it alone.
        self.service.import_v4_reward(str(self.score), "v2", str(moved))
        self.service.import_v4_reward(str(self.score), "v1", str(moved))
        self.assertEqual(sorted(item["label"] for item in self.service.store.v4_labels()), ["v1", "v2"])
        self.assertEqual(self.service.store.query_trajectories(collection="Runs renamed", limit=None)[0], len(self.items(limit=1000)))

    def test_reward_import_never_touches_trajectories_or_reviews(self) -> None:
        self.service.import_path(str(self.runs), "Runs")
        before = self.service.store.all_trajectories()
        trajectory = before[0]
        self.service.save_review(trajectory["id"], {"human_status": "fail"})
        self.service.import_v4_reward(str(self.score), "v1", str(self.runs))
        self.service.import_v4_reward(str(self.score), "v1", str(self.runs))
        self.assertEqual(self.service.store.all_trajectories(), before)
        self.assertEqual(self.service.store.get_review(trajectory["id"], "tester")["human_status"], "fail")

    def test_stills_endpoint_only_serves_the_reward_work_dir(self) -> None:
        self.service.import_v4_reward(str(self.score), "v1", str(self.runs))
        path = self.service.resolve_v4_still("v1", "deck-a", "check/shots/deck-a/1920x1080/01.png")
        self.assertEqual(path.read_bytes(), PNG)
        for bad in ("../../secret.png", "../deck-b/reward.json", str(self.score / "secret.png"), "", "reward.json"):
            with self.subTest(bad=bad), self.assertRaises(PermissionError):
                self.service.resolve_v4_still("v1", "deck-a", bad)
        link = self.score / "work" / "deck-a" / "link.png"
        link.symlink_to(self.score / "secret.png")
        with self.assertRaises(PermissionError):
            self.service.resolve_v4_still("v1", "deck-a", "link.png")
        with self.assertRaises(KeyError):
            self.service.resolve_v4_still("nope", "deck-a", "check/shots/deck-a/1920x1080/01.png")
        with self.assertRaises(FileNotFoundError):
            self.service.resolve_v4_still("v1", "deck-a", "check/shots/deck-a/1920x1080/09.png")

    def test_http_import_and_stills_endpoint(self) -> None:
        import threading
        import urllib.error
        import urllib.parse
        import urllib.request

        from trajectory_workbench.server import create_server

        server = create_server("127.0.0.1", 0, self.base / "index.db", service=self.service)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}"
        try:
            body = json.dumps({"root": str(self.score), "label": "v1", "runs_root": str(self.runs)}).encode()
            request = urllib.request.Request(url + "/api/v4-rewards", data=body, method="POST", headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=5) as response:
                self.assertEqual(json.loads(response.read())["decks"], 2)
            with urllib.request.urlopen(url + "/api/v4-rewards", timeout=5) as response:
                self.assertEqual(json.loads(response.read())["labels"][0]["label"], "v1")
            good = "/api/v4-rewards/v1/deck-a/still?path=" + urllib.parse.quote("check/shots/deck-a/1920x1080/02.png")
            with urllib.request.urlopen(url + good, timeout=5) as response:
                self.assertEqual((response.status, response.headers["Content-Type"]), (200, "image/png"))
            for bad in ("../../secret.png", str(self.score / "secret.png")):
                with self.subTest(bad=bad), self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(url + "/api/v4-rewards/v1/deck-a/still?path=" + urllib.parse.quote(bad), timeout=5)
                self.assertEqual(caught.exception.code, 403)
                caught.exception.close()
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(url + "/api/trajectories?v4_r_min=abc", timeout=5)
            self.assertEqual(caught.exception.code, 400)
            caught.exception.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_import_validates_arguments(self) -> None:
        with self.assertRaises(ValueError):
            self.service.import_v4_reward("relative", "v1", str(self.runs))
        with self.assertRaises(ValueError):
            self.service.import_v4_reward(str(self.score), "", str(self.runs))
        with self.assertRaises(ValueError):
            self.service.import_v4_reward(str(self.score), "v1", "relative/runs")
        with self.assertRaises(ValueError):
            self.service.import_v4_reward(str(self.base), "v1", str(self.runs))


class RlRunTest(unittest.TestCase):
    """An RL run scores every rollout on its own: two rollouts of one task must each
    show their own reward, and a rollout whose scoring timed out shows none."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name).resolve()
        self.service = WorkbenchService(Store(self.base / "index.db"), analyzer=NoJev(), reviewer="tester")
        self.run = self.base / "run"
        for episode, reward in (("g144_i1152_a1", {"R": 0.8, "tier": 4}), ("g144_i1153_a1", {"R": 0.1, "tier": 1}),
                                ("g144_i1154_a1", None), ("g0_i0_a1", {"R": 0.3, "tier": 2})):
            trial = make_trial(self.run / "episodes" / episode / "harbor" / "job" / "id" / "task-x__1", "task-x")
            # Step 0 was scored outside the sandbox: the reward sits in the episode and
            # names the session, not the task.
            if reward and episode.startswith("g0_"):
                write_json(self.run / "episodes" / episode / "reward_work" / "reward.json", {"artifact_id": "slides-session", "ledger": [], **reward})
            elif reward:
                write_json(trial / "verifier" / "work" / "reward.json", {"artifact_id": "task-x", "ledger": [], **reward})

    def tearDown(self) -> None:
        self.service.store.close()
        self.temp.cleanup()

    def test_each_rollout_of_a_step_gets_its_own_reward(self) -> None:
        report = self.service.import_rl_run(str(self.run), "rl-step9", [9])
        # Each fixture trial holds a main trajectory and one subagent.
        self.assertEqual((report["trajectories"], report["rewards"], report["matched_rewards"]), (6, 2, 2))
        self.assertEqual([error["task_id"] for error in report["errors"]], ["g144_i1154_a1"])
        rows = self.service.list_trajectories(collection="rl-step9")["items"]
        by_episode = {row["path"].split("/episodes/")[1].split("/")[0]: row for row in rows}
        self.assertEqual({name: row["v4_tier"] for name, row in by_episode.items()},
                         {"g144_i1152_a1": 4, "g144_i1153_a1": 1, "g144_i1154_a1": None})
        # Importing the step again replaces its rewards instead of adding to them.
        again = self.service.import_rl_run(str(self.run), "rl-step9", [9])
        self.assertEqual((again["replaced_rewards"], again["rewards"]), (2, 2))

    def test_a_reward_scored_outside_the_sandbox_is_matched_by_the_trial_task(self) -> None:
        report = self.service.import_rl_run(str(self.run), "rl-step0", [0])
        self.assertEqual((report["rewards"], report["matched_rewards"]), (1, 1))
        self.assertEqual({row["v4_tier"] for row in self.service.list_trajectories(collection="rl-step0")["items"]}, {2})

    def test_an_index_with_the_old_reward_key_is_migrated(self) -> None:
        import sqlite3
        path = self.base / "old.db"
        db = sqlite3.connect(path)
        db.execute(
            "CREATE TABLE v4_rewards (label TEXT NOT NULL, task_id TEXT NOT NULL, runs_root TEXT NOT NULL, work_dir TEXT NOT NULL, "
            "reward_path TEXT NOT NULL, r_value REAL, masked INTEGER NOT NULL DEFAULT 0, tier INTEGER, tier_name TEXT, seconds REAL, "
            "has_errors INTEGER NOT NULL DEFAULT 0, payload TEXT NOT NULL, imported_at TEXT NOT NULL, PRIMARY KEY (label, task_id))"
        )
        db.execute("INSERT INTO v4_rewards VALUES ('v1', 'deck-a', '/runs', '/w', '/w/reward.json', 0.5, 0, 2, 'x', 1, 0, '{\"R\": 0.5}', 't')")
        db.commit()
        db.close()
        store = Store(path)
        self.addCleanup(store.close)
        self.assertEqual(store.v4_reward("v1", "deck-a"), {"R": 0.5})
        row = {"task_id": "deck-a", "work_dir": "/w", "reward_path": "/w/reward.json", "R": 0.1}
        store.replace_v4_rewards("rl", [{**row, "runs_root": "/run/episodes/a"}, {**row, "runs_root": "/run/episodes/b"}])
        labels = {item["label"]: item for item in store.v4_labels()}
        self.assertEqual((labels["rl"]["decks"], labels["rl"]["runs_root"]), (2, "/run/episodes"))
        self.assertEqual(labels["v1"]["runs_root"], "/runs")

    def test_episode_reward_manual_override_supersedes_verifier_work(self) -> None:
        run_override = self.base / "run_override"
        manual_ep = run_override / "episodes" / "g0_i0_a1"
        manual_trial = make_trial(manual_ep / "harbor" / "job" / "id" / "task-override__1", "task-override")
        write_json(manual_trial / "verifier" / "work" / "reward.json", {
            "artifact_id": "task-override",
            "masked": False,
            "R": 0.0,
            "tier": 0,
            "deck_fault": [{"stage": "load", "kind": "no index.html"}],
            "ledger": [{"id": "c1", "pass": False, "severity": "fatal"}],
        })
        write_json(manual_ep / "reward.json", {
            "state": "masked",
            "masked": True,
            "R": None,
            "tier": None,
            "deck_fault": None,
            "reason": "vllm_engine_dead_exit1",
            "unknown": [],
            "manual": True,
        })

        normal_ep = run_override / "episodes" / "g0_i1_a1"
        normal_trial = make_trial(normal_ep / "harbor" / "job" / "id" / "task-normal__1", "task-normal")
        write_json(normal_trial / "verifier" / "work" / "reward.json", {
            "artifact_id": "task-normal",
            "masked": False,
            "R": 0.8,
            "tier": 3,
            "tier_name": "pass",
            "scorer": "2026-11-10.32",
            "ledger": [{"id": "c2", "pass": False, "severity": "minor"}],
        })
        write_json(normal_ep / "reward.json", {
            "state": "scored",
            "masked": False,
            "R": 0.8,
            "tier": 3,
            "unknown": [],
        })

        self.service.import_rl_run(str(run_override), "rl-override", [0])
        rows = {
            row["task_id"]: row
            for row in self.service.list_trajectories(collection="rl-override", episodes=True)["items"]
        }

        manual_row = rows["task-override"]
        self.assertTrue(manual_row["v4_masked"])
        self.assertIsNone(manual_row["v4_r"])
        self.assertIsNone(manual_row["v4_tier"])
        manual_detail = self.service.get_trajectory(manual_row["id"])["v4_reward"]
        self.assertIsNone(manual_detail["deck_fault"])
        self.assertEqual(manual_detail["failed"], [])
        self.assertEqual(v4_reward.masked_reason(manual_detail), "vllm_engine_dead_exit1")
        self.assertEqual(
            self.service.list_trajectories(
                collection="rl-override",
                episodes=True,
                v4_masked_reason="vllm_engine_dead_exit1",
            )["total"],
            1,
        )

        normal_row = rows["task-normal"]
        self.assertFalse(normal_row["v4_masked"])
        self.assertEqual(normal_row["v4_r"], 0.8)
        self.assertEqual(normal_row["v4_tier"], 3)
        normal_detail = self.service.get_trajectory(normal_row["id"])["v4_reward"]
        self.assertEqual([item["id"] for item in normal_detail["failed"]], ["c2"])
        self.assertEqual(
            Path(normal_detail["reward_path"]).resolve(),
            (normal_trial / "verifier" / "work" / "reward.json").resolve(),
        )


if __name__ == "__main__":
    unittest.main()
