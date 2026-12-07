"""Read a slides-v4 reward scoring root into rows for the `v4_rewards` table.

A scoring root holds `work/<task>/reward.json`, one per deck, plus the stills the scorer
measured (`check/shots/<task>/<viewport>/NN.png`) and, optionally, the raw L3 judge output
(`l3/score-raw.json`). Rows are matched to trajectories later, at read time, by task id
and source-path prefix (see `store.V4_MATCH`); nothing here touches trajectory rows.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

VIEWPORTS = ("1920x1080", "1366x768")
SCALARS = (
    "R", "masked", "tier", "tier_name", "a_L3", "m", "p", "q", "n_minor", "n_l2_normal", "eval_total",
    "scorer", "rubric", "env", "seconds", "timing", "failed_stage", "unknown", "deck_fault", "slides", "derived",
)
STILL_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}


def failed_items(items: Any) -> list[dict[str, Any]]:
    """Ledger items a reader should see: failed ones, without `monitor` severity."""
    return [
        item for item in (items or [])
        if isinstance(item, dict) and item.get("pass") is False and item.get("severity") != "monitor"
    ]


def has_errors(reward: dict[str, Any]) -> bool:
    timing = reward.get("timing") if isinstance(reward.get("timing"), dict) else {}
    return bool(
        reward.get("masked") or reward.get("failed_stage") or reward.get("deck_fault")
        or timing.get("retried") or timing.get("L3_dropped")
    )


def stills(work_dir: Path, task_id: str) -> dict[str, list[str]]:
    """Per viewport, the still paths relative to the work dir, in slide order."""
    found: dict[str, list[str]] = {}
    for viewport in VIEWPORTS:
        folder = work_dir / "check" / "shots" / task_id / viewport
        if folder.is_dir():
            files = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in STILL_SUFFIXES)
            found[viewport] = [p.relative_to(work_dir).as_posix() for p in files]
    return found


def read_deck(work_dir: Path, runs_root: str, task_id: str | None = None) -> dict[str, Any]:
    task_id = task_id or work_dir.name
    reward_path = work_dir / "reward.json"
    reward = json.loads(reward_path.read_text(encoding="utf-8"))
    if not isinstance(reward, dict):
        raise ValueError("reward.json is not an object")
    row: dict[str, Any] = {key: reward.get(key) for key in SCALARS}
    row.update(
        task_id=task_id,
        artifact_id=reward.get("artifact_id"),
        runs_root=runs_root,
        work_dir=str(work_dir),
        reward_path=str(reward_path),
        # Masked is not zero: R stays null and the reasons go to the reader.
        masked=bool(reward.get("masked")) or reward.get("R") is None,
        failed=failed_items(reward.get("ledger")),
        derived_items=failed_items(reward.get("derived_items")),
        has_errors=has_errors(reward),
        stills=stills(work_dir, task_id),
    )
    raw = work_dir / "l3" / "score-raw.json"
    if raw.is_file():
        try:
            judged = json.loads(raw.read_text(encoding="utf-8"))
            critique = judged.get("critique") if isinstance(judged, dict) else None
            if isinstance(critique, str) and critique.strip():
                row["critique"] = critique
        except (OSError, ValueError):  # ValueError: bad JSON, or bytes that are not UTF-8
            pass
    return row


def read_root(root: Path, runs_root: str) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    work = root / "work"
    if not work.is_dir():
        raise ValueError(f"No work/ directory under {root}")
    rows: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for work_dir in sorted(work.iterdir()):
        if not work_dir.is_dir() or work_dir.name.startswith("_"):
            continue
        if not (work_dir / "reward.json").is_file():
            errors.append({"task_id": work_dir.name, "error": "no reward.json"})
            continue
        try:
            row = read_deck(work_dir, runs_root)
        except (OSError, ValueError) as error:
            errors.append({"task_id": work_dir.name, "error": str(error)[:300]})
            continue
        if row["artifact_id"] and row["artifact_id"] != row["task_id"]:
            errors.append({"task_id": row["task_id"], "error": f"artifact_id is {row['artifact_id']!r}; matched by directory name"})
        rows.append(row)
    return rows, errors


EPISODE = re.compile(r"^g(\d+)_i(\d+)_a(\d+)$")
VERL_EPISODE = re.compile(r"^(.+)_a(\d+)_([0-9a-fA-F]{6,})$")
GROUPS_PER_STEP = 16


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _apply_episode_reward_override(
    row: dict[str, Any],
    episode_reward: dict[str, Any],
    episode_reward_path: Path,
) -> None:
    """Apply an episode-level `reward.json` override onto a `verifier/work/reward.json` row.

    RL runs sometimes patch `episode/reward.json` after rollout (for example setting
    `manual: true, masked: true, reason: "vllm_engine_dead_exit1"`) without editing
    `trial/verifier/work/reward.json`. Keep `work_dir` intact so stills still resolve.
    """
    ep_masked = bool(episode_reward.get("masked")) or episode_reward.get("R") is None
    ep_r = None if ep_masked else episode_reward.get("R")
    row_masked = bool(row.get("masked")) or row.get("R") is None
    row_r = None if row_masked else row.get("R")
    if (ep_r is None) != (row_r is None):
        r_differs = True
    elif ep_r is not None and row_r is not None:
        r_differs = abs(float(ep_r) - float(row_r)) > 1e-4
    else:
        r_differs = False

    if not (bool(episode_reward.get("manual")) or ep_masked != row_masked or r_differs):
        return

    row["masked"] = ep_masked
    row["R"] = ep_r
    if "tier" in episode_reward:
        row["tier"] = episode_reward.get("tier")
    if "tier_name" in episode_reward:
        row["tier_name"] = episode_reward.get("tier_name")
    elif ep_masked:
        row["tier_name"] = None
    if "deck_fault" in episode_reward:
        row["deck_fault"] = episode_reward.get("deck_fault")
    if "failed_stage" in episode_reward:
        row["failed_stage"] = episode_reward.get("failed_stage")
    elif ep_masked:
        row["failed_stage"] = None
    if episode_reward.get("scorer") is not None:
        row["scorer"] = episode_reward.get("scorer")
    if ep_masked:
        ep_unknown = episode_reward.get("unknown") if isinstance(episode_reward.get("unknown"), list) else []
        ep_reason = episode_reward.get("reason")
        if ep_unknown:
            row["unknown"] = ep_unknown
        elif isinstance(ep_reason, str) and ep_reason.strip():
            row["unknown"] = [{
                "reason": ep_reason.strip(),
                "stage": "manual" if episode_reward.get("manual") else "episode",
            }]
        else:
            row["unknown"] = []
        row["failed"] = []
        row["derived_items"] = []
    row["has_errors"] = has_errors(row)
    row["reward_path"] = str(episode_reward_path)
    if episode_reward.get("manual"):
        row["manual_override"] = True


def _episode_timestamp(episode: Path) -> float:
    """Completion/request timestamp used to slice timestamp-batched RL runs into steps."""
    for name in ("request.json", "summary.json", "reward.json"):
        candidate = episode / name
        if candidate.is_file():
            return candidate.stat().st_mtime
    return episode.stat().st_mtime


def _find_trial_trajectories(episode: Path) -> list[Path]:
    found = sorted(episode.glob("harbor/*/*/*/agent/trajectory.json"))
    if found:
        return found
    return sorted(episode.glob("harbor/**/agent/trajectory.json"))


def scan_rl_run(
    run_root: Path,
    steps: set[int] | None = None,
    *,
    gap_seconds: float = 3600.0,
    first_step: int = 1,
) -> dict[str, Any]:
    """Scan an RL run's `episodes/` directory in either supported layout.

    1. Legacy `g<group>_i<index>_a<attempt>/`: step = group // 16.
    2. Timestamp-batched `<task_id>_a<attempt>_<hex>/` (e.g. verl 910C): finished episodes
       (those having `summary.json` or `reward.json`) are sorted by `request.json` mtime
       (falling back to `summary.json`/`reward.json`) and split into step batches wherever
       consecutive timestamps are separated by more than `gap_seconds`; batches are numbered
       starting at `first_step`. Unfinished episodes are reported in `unfinished` and skipped.
    """
    episodes = run_root / "episodes"
    if not episodes.is_dir():
        raise ValueError(f"No episodes/ directory under {run_root}")
    if gap_seconds <= 0:
        raise ValueError("gap_seconds must be positive")

    dirs = [p for p in sorted(episodes.iterdir()) if p.is_dir()]
    legacy_dirs: list[tuple[Path, re.Match[str]]] = []
    verl_dirs: list[tuple[Path, re.Match[str]]] = []
    unrecognized: list[str] = []
    for episode in dirs:
        m = EPISODE.match(episode.name)
        if m:
            legacy_dirs.append((episode, m))
            continue
        vm = VERL_EPISODE.match(episode.name)
        if vm:
            verl_dirs.append((episode, vm))
            continue
        unrecognized.append(episode.name)

    rows: list[dict[str, Any]] = []
    trials: list[tuple[str, Path]] = []
    errors: list[dict[str, str]] = []
    batches: list[dict[str, Any]] = []
    unfinished: list[str] = []

    def _collect_episode(episode: Path, step: int, attempt: int, task_fallback: str | None = None) -> None:
        found = _find_trial_trajectories(episode)
        if not found:
            errors.append({"task_id": episode.name, "error": "no trajectory"})
            return
        trial = found[-1].parent.parent
        trials.append((episode.name, trial))
        work_dir = next(
            (
                path
                for path in (trial / "verifier" / "work", episode / "reward_work", episode)
                if (path / "reward.json").is_file()
            ),
            None,
        )
        if work_dir is None:
            errors.append({"task_id": episode.name, "error": "no reward.json (not scored)"})
            return
        try:
            reward = json.loads((work_dir / "reward.json").read_text(encoding="utf-8"))
            result = _read_json_dict(trial / "result.json")
            summary = _read_json_dict(episode / "summary.json")
            request = _read_json_dict(episode / "request.json")
            task_id = (
                (result.get("task_name") if result else None)
                or (summary.get("brief") if summary else None)
                or (request.get("brief") if request else None)
                or (reward.get("artifact_id") or reward.get("brief") if isinstance(reward, dict) else None)
                or task_fallback
            )
            if not task_id:
                raise ValueError("neither result.json nor reward.json names the task")
            row = read_deck(work_dir, str(episode), str(task_id))
            episode_reward_path = episode / "reward.json"
            if work_dir != episode and episode_reward_path.is_file():
                ep_reward = _read_json_dict(episode_reward_path)
                if ep_reward is not None:
                    _apply_episode_reward_override(row, ep_reward, episode_reward_path)
        except (OSError, ValueError) as error:
            errors.append({"task_id": episode.name, "error": str(error)[:300]})
            return
        row.update(episode=episode.name, rl_step=step, attempt=attempt)
        rows.append(row)

    if legacy_dirs:
        layout = "group_index"
        for episode, match in legacy_dirs:
            step = int(match.group(1)) // GROUPS_PER_STEP
            if steps is not None and step not in steps:
                continue
            _collect_episode(episode, step, int(match.group(3)))
    else:
        layout = "timestamp_batches"
        finished: list[dict[str, Any]] = []
        for episode, match in verl_dirs:
            has_summary = (episode / "summary.json").is_file()
            has_reward = (episode / "reward.json").is_file()
            if not has_summary and not has_reward:
                unfinished.append(episode.name)
                continue
            summary = _read_json_dict(episode / "summary.json")
            request = _read_json_dict(episode / "request.json")
            task_hint = (
                (summary.get("brief") if summary else None)
                or (request.get("brief") if request else None)
                or match.group(1)
            )
            finished.append({
                "path": episode,
                "name": episode.name,
                "attempt": int(match.group(2)),
                "task_hint": str(task_hint),
                "ts": _episode_timestamp(episode),
            })
        finished.sort(key=lambda item: (item["ts"], item["name"]))
        raw_batches: list[list[dict[str, Any]]] = []
        for item in finished:
            if not raw_batches or (item["ts"] - raw_batches[-1][-1]["ts"]) > gap_seconds:
                raw_batches.append([item])
            else:
                raw_batches[-1].append(item)
        for batch_idx, batch in enumerate(raw_batches):
            step = first_step + batch_idx
            selected = steps is None or step in steps
            batches.append({
                "step": step,
                "start": datetime.fromtimestamp(batch[0]["ts"], UTC).isoformat(),
                "end": datetime.fromtimestamp(batch[-1]["ts"], UTC).isoformat(),
                "episodes": len(batch),
                "tasks": len({entry["task_hint"] for entry in batch}),
                "selected": selected,
            })
            if not selected:
                continue
            for entry in batch:
                _collect_episode(entry["path"], step, entry["attempt"], task_fallback=entry["task_hint"])

    return {
        "layout": layout,
        "rows": rows,
        "trials": trials,
        "errors": errors,
        "batches": batches,
        "unfinished": unfinished,
        "unrecognized": unrecognized,
    }


def read_rl_run(run_root: Path, steps: set[int] | None = None) -> tuple[list[dict[str, Any]], list[Path], list[dict[str, str]]]:
    """Read an RL run's `episodes/` directory (returns `(rows, trials, errors)`)."""
    scan = scan_rl_run(run_root, steps)
    return scan["rows"], [trial for _, trial in scan["trials"]], scan["errors"]


DEFAULT_TOP_TIER = 4
DONE_TIER = DEFAULT_TOP_TIER
SCORER_REVISION = re.compile(r"\.(\d+)$")


def top_tier_for_scorer(scorer: Any) -> int:
    """Top (passing) tier number for a v4 scorer version.

    Scorers up through `.21` use a 0-4 ladder (tier 4 = pass); `.32` and newer removed
    L2 severe and use a 0-3 ladder (tier 3 = pass).
    """
    if isinstance(scorer, str):
        match = SCORER_REVISION.search(scorer.strip())
        if match and int(match.group(1)) >= 32:
            return 3
    return DEFAULT_TOP_TIER


def is_masked(reward: dict[str, Any] | None) -> bool:
    """Whether a reward is masked (unscored / invalid, not zero)."""
    if not reward:
        return True
    return bool(reward.get("masked")) or reward.get("R") is None


def is_top_tier(reward: dict[str, Any] | None) -> bool:
    """Single source of truth for whether a v4 reward reached the top (passing) tier.

    Uses the reward's own metadata so 0-4 and 0-3 (`.32`) scorers coexist accurately:
    - masked rewards (or missing R) are never top tier;
    - `tier_name == "pass"` (case-insensitive) is always top tier;
    - otherwise `tier >= top_tier_for_scorer(scorer)` (3 for `.32+`, 4 by default).
    """
    if not reward or is_masked(reward):
        return False
    tier_name = reward.get("tier_name")
    if isinstance(tier_name, str) and tier_name.strip().lower() == "pass":
        return True
    tier = reward.get("tier")
    if isinstance(tier, int) and not isinstance(tier, bool):
        return tier >= top_tier_for_scorer(reward.get("scorer"))
    return False


def status(reward: dict[str, Any]) -> str:
    """Did the deck do the job, where a yes / no is needed (same rule as store.V4_STATUS):
    only the top tier counts as done; a masked reward is unknown. The tier itself, not this,
    is what readers are shown: every tier above 0 has its own range of R."""
    if is_masked(reward):
        return "unknown"
    return "pass" if is_top_tier(reward) else "fail"


SUBSCORE_KEYS = ("a_L3", "m", "p", "q")


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 4) if values else None


def _quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    pos = (len(ordered) - 1) * q
    lo = int(pos)
    hi = min(len(ordered) - 1, lo + 1)
    frac = pos - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac, 4)


def masked_reason(reward: dict[str, Any]) -> str | None:
    """Primary reason why a deck is masked, or None if not masked.

    Kept in sync with the SQL expression in `store.Store.query_trajectories(v4_masked_reason=...)`.
    """
    if status(reward) != "unknown":
        return None
    stage = reward.get("failed_stage")
    if isinstance(stage, str) and stage.strip():
        return stage.strip()
    fault = reward.get("deck_fault")
    if fault:
        return "deck_fault"
    unknown = reward.get("unknown")
    if isinstance(unknown, list):
        for entry in unknown:
            if isinstance(entry, dict) and isinstance(entry.get("reason"), str) and entry["reason"].strip():
                return entry["reason"].strip()
    timing = reward.get("timing") if isinstance(reward.get("timing"), dict) else {}
    if timing.get("L3_dropped"):
        return "L3_dropped"
    if timing.get("retried"):
        return "retried"
    return "unknown"


def _masked_subdetail(reward: dict[str, Any]) -> str | None:
    unknown = reward.get("unknown")
    if isinstance(unknown, list):
        for entry in unknown:
            if isinstance(entry, dict):
                check = entry.get("check")
                if isinstance(check, str) and check.strip():
                    return check.strip()
                reason = entry.get("reason")
                stage = entry.get("stage")
                if reason and stage:
                    return f"{reason}:{stage}"
    fault = reward.get("deck_fault")
    if isinstance(fault, list) and fault and isinstance(fault[0], dict) and fault[0].get("kind"):
        return str(fault[0]["kind"])
    return None


def collection_stats(decks: list[dict[str, Any]]) -> dict[str, Any] | None:
    """What the rewards of a collection say together: how R and tiers are spread, and for
    each failed check, on how many decks it failed. `decks` is [{id, reward}].

    `r_with` / `r_without` are the mean R of decks with and without the failed check: a
    description of this collection, not the effect of the check (a check that fails mostly
    on hard tasks has a low `r_with` whatever it costs).
    """
    if not decks:
        return None
    scored = [deck["reward"]["R"] for deck in decks if status(deck["reward"]) != "unknown"]
    ordered = sorted(scored)
    tiers: dict[tuple[Any, Any, bool], int] = {}
    max_tier_seen: int | None = None
    masked_by_reason: dict[str, dict[str, Any]] = {}
    deck_fault_count = 0
    deck_fault_kinds: dict[str, int] = {}
    retried_count = 0
    l3_dropped_count = 0
    subscore_vals: dict[str, list[float]] = {k: [] for k in SUBSCORE_KEYS}
    for deck in decks:
        reward = deck["reward"]
        st = status(reward)
        top = st == "pass"
        key = ("masked", None, False) if st == "unknown" else (reward.get("tier"), reward.get("tier_name"), top)
        tiers[key] = tiers.get(key, 0) + 1
        inferred_top = top_tier_for_scorer(reward.get("scorer"))
        if reward.get("scorer") is not None:
            max_tier_seen = inferred_top if max_tier_seen is None else max(max_tier_seen, inferred_top)
        if st != "unknown" and isinstance(reward.get("tier"), int) and not isinstance(reward.get("tier"), bool):
            max_tier_seen = reward["tier"] if max_tier_seen is None else max(max_tier_seen, reward["tier"])
        if st == "unknown":
            reason = masked_reason(reward) or "unknown"
            bucket = masked_by_reason.setdefault(reason, {"reason": reason, "count": 0, "details": {}})
            bucket["count"] += 1
            sub = _masked_subdetail(reward)
            if sub:
                bucket["details"][sub] = bucket["details"].get(sub, 0) + 1
        fault = reward.get("deck_fault")
        if fault:
            deck_fault_count += 1
            faults = fault if isinstance(fault, list) else [fault]
            seen_kinds: set[str] = set()
            for f in faults:
                kind = str(f.get("kind") or f.get("stage") or "unknown") if isinstance(f, dict) else str(f)[:60]
                if kind not in seen_kinds:
                    seen_kinds.add(kind)
                    deck_fault_kinds[kind] = deck_fault_kinds.get(kind, 0) + 1
        timing = reward.get("timing") if isinstance(reward.get("timing"), dict) else {}
        if timing.get("retried"):
            retried_count += 1
        if timing.get("L3_dropped"):
            l3_dropped_count += 1
        for k in SUBSCORE_KEYS:
            val = reward.get(k)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                subscore_vals[k].append(float(val))
    histogram = [0] * 10
    for value in scored:
        histogram[min(9, max(0, int(value * 10)))] += 1
    checks: dict[str, dict[str, Any]] = {}
    for deck in decks:
        reward = deck["reward"]
        seen: set[str] = set()
        for item in reward.get("failed") or []:
            check_id = str(item.get("id") or "?")
            entry = checks.setdefault(check_id, {"id": check_id, "layer": item.get("layer"), "severities": {}, "decks": 0, "slides": 0, "r": []})
            entry["slides"] += len(item.get("slides") or [])
            if check_id in seen:
                continue
            seen.add(check_id)
            entry["decks"] += 1
            severity = item.get("severity") or "?"
            entry["severities"][severity] = entry["severities"].get(severity, 0) + 1
            if status(reward) != "unknown":
                entry["r"].append(reward["R"])
    total_r = sum(scored)
    rows = []
    for entry in checks.values():
        with_r = entry.pop("r")
        without = len(scored) - len(with_r)
        rows.append({
            **entry,
            "share": round(entry["decks"] / len(decks), 3),
            "r_with": _mean(with_r),
            "r_without": round((total_r - sum(with_r)) / without, 4) if without else None,
            "n_with": len(with_r),
            "n_without": without,
        })
    rows.sort(key=lambda row: (-row["decks"], row["id"]))
    masked_total = len(decks) - len(scored)
    masked_reasons = [
        {
            "reason": bucket["reason"],
            "count": bucket["count"],
            "share_of_masked": round(bucket["count"] / masked_total, 4) if masked_total else 0.0,
            "share_of_decks": round(bucket["count"] / len(decks), 4),
            "details": [
                {"label": label, "count": count}
                for label, count in sorted(bucket["details"].items(), key=lambda pair: (-pair[1], pair[0]))
            ],
        }
        for bucket in sorted(masked_by_reason.values(), key=lambda item: (-item["count"], item["reason"]))
    ]
    subscores = {
        k: {
            "n": len(vals),
            "mean": _mean(vals),
            "p50": _quantile(vals, 0.5),
            "p90": _quantile(vals, 0.9),
        }
        for k, vals in subscore_vals.items()
    }
    statuses = {name: sum(1 for deck in decks if status(deck["reward"]) == name) for name in ("pass", "fail", "unknown")}
    return {
        "decks": len(decks),
        "scored": len(scored),
        "masked": masked_total,
        "r_mean": _mean(scored),
        "r_median": round(ordered[len(ordered) // 2] if len(ordered) % 2 else (ordered[len(ordered) // 2 - 1] + ordered[len(ordered) // 2]) / 2, 4) if ordered else None,
        "statuses": statuses,
        "top_tier": statuses["pass"],
        "max_tier": max_tier_seen if max_tier_seen is not None else DEFAULT_TOP_TIER,
        "tiers": [
            {"tier": tier, "name": name, "count": count, "is_top": top}
            for (tier, name, top), count in sorted(
                tiers.items(),
                key=lambda item: (item[0][0] == "masked", not item[0][2], -(item[0][0] if isinstance(item[0][0], int) else -1), str(item[0][1] or "")),
            )
        ],
        "histogram": histogram,
        "clean": sum(1 for deck in decks if not (deck["reward"].get("failed") or [])),
        "checks": rows,
        "masked_reasons": masked_reasons,
        "scorer_events": {
            "deck_fault": deck_fault_count,
            "retried": retried_count,
            "L3_dropped": l3_dropped_count,
            "deck_fault_kinds": [
                {"kind": kind, "count": count}
                for kind, count in sorted(deck_fault_kinds.items(), key=lambda pair: (-pair[1], pair[0]))
            ],
        },
        "subscores": subscores,
    }
