from __future__ import annotations

import base64
import binascii
import contextlib
import getpass
import hashlib
import json
import os
import re
import threading
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

from trajectory_workbench import adapters as adapter_registry
from trajectory_workbench import (
    artifact, digest, excerpt, explorer, exporter, harness, practice, readiness, rewrite, rewrite_annotations, rewrite_review, search, signals,
)
from trajectory_workbench.insights import artifact_diff, compare_runs, error_aggregation
from trajectory_workbench.jev import (
    HARNESS_FLAG,
    STEP_FLAG_LABELS,
    STEP_NOULS,
    UNVALIDATED,
    flag_threshold,
    STEP_VERSION,
    TASK_VERSION,
    JevAnalyzer,
    JevUnavailable,
    outcome_consistency,
)
from trajectory_workbench.adapters.common import FAILURE_KIND_LABELS, classify_reason, estimate_tokens
from trajectory_workbench.ledgers import LEDGER_VERSION, build_ledgers
from trajectory_workbench.models import NormalizedRun
from trajectory_workbench.registry import Registry
from trajectory_workbench.store import Store, now, trajectory_id
from trajectory_workbench import v4_reward


IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
# Run metadata worth keeping on the index row for the episode tree.
EXTRA_META = ("subagent_type", "description", "context_reason", "post_compaction", "spawn_depth")
SPAWN_TOOLS = {"Agent", "Task", "spawn_agent"}
EXPORT_ROOT = Path(os.environ.get("TRAJECTORY_WORKBENCH_EXPORT_ROOT", str(Path.home() / "trajectory-exports"))).expanduser()
# No leading dot: ".." would resolve outside the export root.
EXPORT_NAME = re.compile(r"[\w-][\w.-]{0,119}")
SNIPPET_TRAJECTORIES = 20
# What a list row keeps of the Jev summary: what web/views/library.js reads.
LIST_JEV_KEYS = ("final_claim", "turning_candidates", "claims_done_unverified")
# Index columns the list, queue and statistics need (the signals JSON, instruction and
# per-call data are the heavy ones and are left out).
SUMMARY_COLUMNS = (
    "id", "collection", "adapter_id", "path", "title", "run_id", "task_key", "task_id", "model", "harness",
    "group_key", "group_role", "segment", "outcome_status", "outcome_score", "outcome_reason", "infra_failure",
    "failure_kind", "steps", "tool_calls", "tool_errors", "duration_ms", "tokens", "flags", "jev_summary", "imported_at",
    "episode_head", "episode", "extra", "ready", "completion_tokens", "context_peak", "max_turn_output_tokens",
    "thinking_ratio", "loop_step_ratio", "design_behaviour",
)
CACHE_SIZE = 24
# Rewrite review pages (aligned diffs of one record) kept in memory.
REVIEW_CACHE_SIZE = 16
BATCH_NAME = re.compile(r"[\w.-]{1,80}")


def default_reviewer() -> str:
    """Reviews are keyed by account name; USER can be unset or wrong under launchers."""
    configured = os.environ.get("TRAJECTORY_WORKBENCH_REVIEWER")
    if configured:
        return configured
    try:
        import pwd

        return pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError):
        return getpass.getuser() or "me"


# Consecutive failures that stop a Jev batch (see run_batch).
BATCH_STOP_AFTER = 3


class Jobs:
    """Background jobs (imports, batch Jev analysis) with pollable progress."""

    def __init__(self) -> None:
        self._jobs: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def start(self, kind: str, target: Callable[[Callable[..., None]], Any], *, scope: str | None = None,
              exclusive: bool = False) -> dict[str, Any]:
        """Start a job. `scope` says what it works on (a collection name; "" is all of them).
        With `exclusive`, a job of the same kind and scope that is still running is returned
        instead of starting a second one: a second click must not pay for the same work twice."""
        job_id = uuid.uuid4().hex[:12]
        job = {"id": job_id, "kind": kind, "scope": scope, "status": "running", "done": 0, "total": None,
               "message": "", "result": None, "error": None, "started_at": now()}
        with self._lock:
            if exclusive:
                for other in self._jobs.values():
                    if other["kind"] == kind and other["scope"] == scope and other["status"] == "running":
                        return dict(other)
            self._jobs[job_id] = job

        def progress(done: int | None = None, total: int | None = None, message: str | None = None) -> None:
            with self._lock:
                if done is not None:
                    job["done"] = done
                if total is not None:
                    job["total"] = total
                if message is not None:
                    job["message"] = message

        def run() -> None:
            try:
                result = target(progress)
                with self._lock:
                    job.update(status="done", result=result, finished_at=now())
            except Exception as error:  # surfaced to the UI
                with self._lock:
                    job.update(status="failed", error=str(error), finished_at=now())

        threading.Thread(target=run, daemon=True).start()
        return dict(job)

    def get(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            if job_id not in self._jobs:
                raise KeyError(job_id)
            return dict(self._jobs[job_id])

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(job) for job in self._jobs.values()]


NO_ORIGINAL = "原始集合里没有这条样本"


def _gate_not_compared(gate: dict[str, Any], why: str) -> None:
    """A record that was not compared with its original (no original, or the diff failed)
    has an empty change list, which would read as "nothing wrong": exclude it unless a
    person decided otherwise."""
    gate["reasons"].append({"level": "exclude", "text": "无法比较：" + why})
    if not any(reason["level"] == "override" for reason in gate["reasons"]):
        gate["decision"] = "exclude"


def _scan_usable(steps: dict[str, Any]) -> bool:
    """False only for a step scan where requests failed and none succeeded."""
    return not steps.get("errors") or bool((steps.get("summary") or {}).get("analyzed_steps"))


class WorkbenchService:
    def __init__(
        self,
        store: Store,
        analyzer: JevAnalyzer | None = None,
        reviewer: str | None = None,
        legacy_registry: Path | None = None,
    ) -> None:
        self.store = store
        self.analyzer = analyzer or JevAnalyzer()
        self.reviewer = reviewer or default_reviewer()
        self.jobs = Jobs()
        self._cache: OrderedDict[str, tuple[tuple, NormalizedRun]] = OrderedDict()
        self._review_cache: OrderedDict[tuple, dict[str, Any]] = OrderedDict()
        self._cache_lock = threading.Lock()
        self._paid_locks: dict[tuple[str, str], threading.Lock] = {}
        self._derived_cache: OrderedDict[str, tuple[NormalizedRun, dict[str, Any]]] = OrderedDict()
        if legacy_registry is not None:
            self.migrate_legacy(legacy_registry)

    # -- import -------------------------------------------------------------------------

    def migrate_legacy(self, registry_path: Path) -> int:
        """Import runs listed in the old JSON registry once, when the index is empty."""
        if self.store.list_sources(check_exists=False) or not registry_path.expanduser().is_file():
            return 0
        imported = 0
        for entry in Registry(registry_path).list_entries():
            if entry.available:
                try:
                    self.import_path(entry.path, "MoH runs")
                    imported += 1
                except ValueError:
                    continue
        return imported

    def import_path(
        self,
        source_path: str,
        collection: str | None = None,
        progress: Callable[..., None] | None = None,
        index_text: bool = True,
    ) -> dict[str, Any]:
        supplied = Path(source_path).expanduser()
        if not supplied.is_absolute():
            raise ValueError("Path must be absolute")
        root = supplied.resolve()
        if not root.exists():
            raise ValueError(f"Path does not exist: {root}")
        name = (collection or "").strip() or root.name
        sources = list(adapter_registry.discover(root))
        if not sources:
            raise ValueError(
                "No trajectories recognized. Supported: Claude Code sessions, Codex rollouts, "
                "ATIF trajectory.json / Harbor trials, TraceLab trials, chat/SFT JSONL, MoH runs."
            )
        report = {"collection": name, "sources": 0, "trajectories": 0, "errors": [], "adapters": {}}
        # Collections that lose a source to this import need their episodes regrouped too.
        affected = {name}
        for _, path in sources:
            previous = self.store.source_collection(hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:16])
            if previous:
                affected.add(previous)
        for index, (adapter, path) in enumerate(sources, start=1):
            if progress:
                progress(done=report["trajectories"], message=f"{index}/{len(sources)} {path.name}")
            try:
                rows = self._index_source(adapter, path, name, progress, report["trajectories"], index_text)
            except Exception as error:
                report["errors"].append({"path": str(path), "error": str(error)[:300]})
                continue
            if not rows:
                report["errors"].append({"path": str(path), "error": "source yielded 0 trajectories (unrecognized or empty format)"})
                continue
            report["sources"] += 1
            report["trajectories"] += len(rows)
            report["adapters"][adapter.adapter_id] = report["adapters"].get(adapter.adapter_id, 0) + len(rows)
        if report["sources"]:
            if progress:
                progress(done=report["trajectories"], message="整理 episode")
            for collection_name in sorted(affected):
                self.store.rebuild_episodes(collection_name)
            self.store.prune_step_text()
        if progress:
            progress(done=report["trajectories"], message="完成")
        return report

    def _index_source(self, adapter: Any, path: Path, collection: str, progress, offset: int, index_text: bool = True) -> list[dict[str, Any]]:
        source_id = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:16]
        fingerprint = json.dumps(adapter_registry.fingerprint(adapter, path))
        rows: list[dict[str, Any]] = []
        stamp = now()
        # Text is replaced per trajectory as it is indexed (a run's steps never straddle a
        # flush), so a failed import leaves every trajectory with either its old or its
        # new text; text of trajectories that disappeared is pruned after the import.
        pending_ids: set[str] = set()
        pending_text: list[tuple[str, int, str]] = []
        for locator, run in adapter.iter_runs(path):
            key = None if locator is None else str(locator.get("key") or locator.get("offset"))
            row = self._row(run, trajectory_id(path, key), source_id, collection, adapter.adapter_id, path, locator, fingerprint, stamp)
            rows.append(row)
            pending_ids.add(row["id"])
            if index_text:
                pending_text.extend(
                    (row["id"], message["step"], body)
                    for message in run.messages
                    if message["role"] != "system" and (body := search.step_body(message))
                )
            if len(pending_text) >= 5000 or len(pending_ids) >= 500:
                self.store.replace_step_text(pending_ids, pending_text)
                pending_ids, pending_text = set(), []
            if progress and len(rows) % 20 == 0:
                progress(done=offset + len(rows))
        self.store.replace_step_text(pending_ids, pending_text)
        inherit_group_titles(rows)
        self.store.upsert_source(source_id, str(path), adapter.adapter_id, collection)
        self.store.replace_source_trajectories(source_id, rows)
        with self._cache_lock:
            for row in rows:
                self._cache.pop(row["id"], None)
        return rows

    def _row(self, run, row_id, source_id, collection, adapter_id, path, locator, fingerprint, stamp) -> dict[str, Any]:
        computed = signals.compute(run)
        tool_stats, error_templates = explorer.run_tool_stats(run)
        ready = readiness.check(run, computed["values"]["harness"])
        metrics = run.metrics
        meta = run.meta or {}
        outcome = run.outcome or {}
        duration = metrics.get("wall_ms")
        if duration is None and metrics.get("has_clock"):
            duration = metrics.get("max_offset_ms")
        keys = {key: meta.get(key) for key in ("group_key", "self_key", "parent_key")}
        scope = (lambda value: f"{source_id}/{value}" if value else None) if meta.get("episode_scope") == "source" else (lambda value: value)
        # Sample ids and session ids that are only unique within one file / trial get the
        # source as a prefix (spawned-thread keys on calls too, so links still match).
        keys = {key: scope(value) for key, value in keys.items()}
        role = meta.get("group_role")
        outcome_detail = outcome.get("detail") if isinstance(outcome.get("detail"), dict) else {}
        failure_kind = outcome_detail.get("failure_kind")
        if failure_kind is None and (outcome.get("status") or "unknown") != "pass" and outcome.get("reason"):
            classified = classify_reason(str(outcome.get("reason")))
            failure_kind = (classified or {}).get("kind")
        return {
            "id": row_id,
            "source_id": source_id,
            "collection": collection,
            "adapter_id": adapter_id,
            "path": str(path),
            "locator": locator,
            "title": run.title,
            "run_id": run.run_id,
            "task_key": (run.task or {}).get("key"),
            "task_id": (run.task or {}).get("id"),
            "instruction": ((run.task or {}).get("instruction") or "")[:4000],
            "model": meta.get("model") or metrics.get("model"),
            "harness": meta.get("harness"),
            "group_key": keys["group_key"],
            "group_role": role,
            "segment": meta.get("segment"),
            "outcome_status": outcome.get("status") or "unknown",
            "outcome_score": outcome.get("score"),
            "outcome_reason": outcome.get("reason"),
            "infra_failure": outcome.get("infra_failure"),
            "failure_kind": failure_kind,
            "steps": len(run.messages),
            "tool_calls": len(run.tools),
            "tool_errors": computed["values"]["tool_errors"],
            "duration_ms": duration,
            "tokens": metrics.get("total_tokens"),
            "flags": [flag["key"] for flag in computed["flags"]],
            "signals": computed,
            "jev_summary": None,
            "fingerprint": fingerprint,
            "imported_at": stamp,
            "self_key": keys["self_key"],
            "parent_key": keys["parent_key"],
            "parent_call_id": meta.get("parent_call_id"),
            # Until the episode rebuild at the end of the import, only mains count.
            "episode_head": 0 if role in {"segment", "subagent"} else 1,
            "episode": None,
            "extra": {key: meta[key] for key in EXTRA_META if meta.get(key) not in (None, "")} or None,
            # Calls that can launch a subagent, so the episode tree never reparses sources.
            "spawn_calls": [
                {"call_id": tool["id"], "step": tool["step"], "tool": tool["name"], "spawned": scope(tool.get("spawned"))}
                for tool in run.tools
                if tool.get("spawned") or tool["name"].split("__")[-1] in SPAWN_TOOLS
            ] or None,
            "tool_stats": tool_stats or None,
            "error_templates": error_templates or None,
            "readiness": ready,
            "ready": ready["ready"],
            "completion_tokens": computed["values"].get("completion_tokens"),
            "context_peak": computed["values"].get("context_peak"),
            "max_turn_output_tokens": computed["values"].get("max_turn_output_tokens"),
            "thinking_ratio": computed["values"].get("thinking_ratio"),
            "loop_step_ratio": computed["values"].get("loop_step_ratio"),
            "design_behaviour": computed["values"].get("design_behaviour"),
        }

    def start_import(self, source_path: str, collection: str | None, index_text: bool = True) -> dict[str, Any]:
        supplied = Path(source_path).expanduser()
        if not supplied.is_absolute():
            raise ValueError("Path must be absolute")
        if not supplied.exists():
            raise ValueError(f"Path does not exist: {supplied}")
        return self.jobs.start("import", lambda progress: self.import_path(source_path, collection, progress, index_text))

    # -- corrections ---------------------------------------------------------------------

    def export_corrections(self, collection: str | None, kind: str) -> str:
        """JSONL of SFT samples or DPO pairs from reviews with a turning step and correction."""
        if kind not in {"sft", "dpo"}:
            raise ValueError("kind must be sft or dpo")
        lines = []
        for review in self.store.reviews(collection):
            if not review.get("turning_step") or not (review.get("correction") or "").strip():
                continue
            try:
                row, run = self._load(review["trajectory_id"], cache=False)
            except (FileNotFoundError, KeyError, OSError, ValueError):
                continue
            samples = rewrite.correction_samples(run, row, review)
            if samples:
                lines.append(json.dumps(samples[kind], ensure_ascii=False))
        return "\n".join(lines) + ("\n" if lines else "")

    # -- rewrite review (any harness, any pipeline) ---------------------------------------

    def create_rewrite_batch(
        self,
        name: str,
        original: str,
        rewritten: str | None = None,
        rewritten_path: str | None = None,
        annotations: str | None = None,
        progress: Callable[..., None] | None = None,
    ) -> dict[str, Any]:
        """A batch pairs an original and a rewritten collection by sample id; `rewritten_path`
        imports the rewritten trajectories first, `annotations` attaches what the pipeline
        recorded (read-only)."""
        name = (name or "").strip()
        if not BATCH_NAME.fullmatch(name):
            raise ValueError("batch name: 1–80 letters, digits, '.', '_' or '-'")
        if self.store.rewrite_batch(name) is not None:
            raise ValueError(f"a rewrite batch named {name!r} already exists")
        collections = {item["collection"] for item in self.store.collections()}
        if original not in collections:
            raise ValueError(f"no collection named {original!r}")
        # Read the annotations before importing anything, so a bad path fails fast.
        loaded = rewrite_annotations.load(Path(annotations)) if annotations else None
        if rewritten_path:
            rewritten = (rewritten or "").strip() or name
            if rewritten == original:
                raise ValueError("the rewritten collection must not be the original one")
            report = self.import_path(rewritten_path, rewritten, progress)
            if not report["trajectories"]:
                raise ValueError(f"no trajectories found in {rewritten_path}")
        elif rewritten not in collections:
            raise ValueError(f"no collection named {rewritten!r}")
        if rewritten == original:
            raise ValueError("the rewritten collection must not be the original one")
        batch = {
            "id": name,
            "name": name,
            "original_collection": original,
            "rewritten_collection": rewritten,
            "annotations": {key: loaded[key] for key in ("adapter", "path", "meta")} if loaded else None,
            "plan": loaded["plan"] if loaded else {},
            "settings": {"gate_warnings": list(rewrite_review.GATE_WARNINGS)},
        }
        self.store.save_rewrite_batch(batch, loaded["records"] if loaded else {})
        listing = self.rewrite_batch_records(name)
        return {
            "batch": {"id": name, "original": original, "rewritten": rewritten, "annotations": (batch["annotations"] or {}).get("adapter")},
            "records": len(listing["records"]),
            "paired": sum(1 for r in listing["records"] if r["original"] and r["rewritten"]),
            "annotated": len(loaded["records"]) if loaded else 0,
        }

    def start_rewrite_batch(self, **fields: Any) -> dict[str, Any]:
        return self.jobs.start("rewrite-batch", lambda progress: self.create_rewrite_batch(**fields, progress=progress))

    def rewrite_batches(self) -> dict[str, Any]:
        return {"batches": self.store.rewrite_batches()}

    def _rewrite_batch(self, batch_id: str) -> dict[str, Any]:
        batch = self.store.rewrite_batch(batch_id)
        if batch is None:
            raise KeyError(batch_id)
        return batch

    def rewrite_batch_records(self, batch_id: str) -> dict[str, Any]:
        """The batch's samples: every rewritten one plus any the pipeline reported on."""
        batch = self._rewrite_batch(batch_id)
        after = self.store.find_runs(batch["rewritten_collection"])
        counts = self.store.rewrite_annotation_counts(batch_id)
        before = self.store.find_runs(batch["original_collection"], None) if after or counts else {}
        judged: dict[str, int] = {}
        for verdict in self.store.rewrite_verdicts(batch_id, reviewer=self.reviewer):
            judged[verdict["sample_id"]] = judged.get(verdict["sample_id"], 0) + 1
        records = []
        for sample in set(after) | set(counts):
            a, b = after.get(sample), before.get(sample)
            row = a or b or {}
            records.append({
                "sample_id": sample,
                "group_key": row.get("group_key"),
                "role": row.get("group_role") or "main",
                "segment": row.get("segment"),
                "original": {"id": b["id"], "steps": b["steps"]} if b else None,
                "rewritten": {"id": a["id"], "steps": a["steps"], "title": a["title"]} if a else None,
                **(counts.get(sample) or {"status": None, "changes": None, "warned": None}),
                "verdicts": judged.get(sample, 0),
            })
        records.sort(key=lambda r: (r["group_key"] or r["sample_id"], r["segment"] or 0, r["sample_id"]))
        summary = {key: value for key, value in batch.items() if key != "plan"}
        summary["plan_items"] = len((batch.get("plan") or {}).get("items") or {})
        return {"batch": summary, "records": records}

    def _rewrite_diff(self, batch_id: str, sample_id: str, before_row: dict[str, Any] | None, after_row: dict[str, Any], annotation: dict[str, Any] | None) -> dict[str, Any]:
        """The verdict-independent part of a record page, cached while both sources are unchanged."""
        key = (batch_id, sample_id, (before_row or {}).get("fingerprint"), after_row.get("fingerprint"))
        with self._cache_lock:
            if key in self._review_cache:
                self._review_cache.move_to_end(key)
                return self._review_cache[key]
        _, after_run = self._load(after_row["id"])
        before_run = self._load(before_row["id"])[1] if before_row else None
        result = rewrite_review.review(before_run, after_run, annotation)
        with self._cache_lock:
            self._review_cache[key] = result
            while len(self._review_cache) > REVIEW_CACHE_SIZE:
                self._review_cache.popitem(last=False)
        return result

    def rewrite_record(self, batch_id: str, sample_id: str) -> dict[str, Any]:
        batch = self._rewrite_batch(batch_id)
        after_row = self.store.find_runs(batch["rewritten_collection"], [sample_id]).get(sample_id)
        before_row = self.store.find_runs(batch["original_collection"], [sample_id]).get(sample_id)
        annotation = self.store.rewrite_annotation(batch_id, sample_id)
        if after_row is None and before_row is None and annotation is None:
            raise KeyError(sample_id)
        status = {"value": annotation["status"], "reason": annotation.get("reason")} if annotation and annotation.get("status") else None
        verdicts = {item["key"]: item for item in self.store.rewrite_verdicts(batch_id, sample_id, self.reviewer)}
        settings = batch.get("settings") or {}
        payload: dict[str, Any] = {
            "batch": {key: value for key, value in batch.items() if key != "plan"},
            "sample_id": sample_id,
            "original": {"id": before_row["id"], "steps": before_row["steps"], "title": before_row["title"]} if before_row else None,
            "rewritten": {"id": after_row["id"], "steps": after_row["steps"], "title": after_row["title"]} if after_row else None,
            "status": status,
            "verdicts": verdicts,
        }
        if after_row is None:
            payload.update(rows=[], changes=[], residue=[], syncs=[], segments=[], harness=None, unplaced=[], plan={"items": {}, "fates": {}})
            payload["gate"] = rewrite_review.gate(status=status or {"value": "missing"}, changes=[], residue_items=[], syncs=[], verdicts=verdicts, warnings=settings.get("gate_warnings") or [])
            return payload
        result = self._rewrite_diff(batch_id, sample_id, before_row, after_row, annotation)
        segments, syncs = self._rewrite_neighbours(batch, sample_id, after_row)
        syncs += [
            {"direction": "pipeline", "from": item.get("from"), "to": item.get("to"), "ok": item.get("ok"), "detail": item.get("detail")}
            for item in (annotation or {}).get("sync") or []
        ]
        changes = [dict(change) for change in result["changes"]]
        # A continuation rebuilt from the previous segment's rewritten summary is explained
        # by that summary's edits, not an edit of its own.
        rebuilt = {s["down_step"] for s in syncs if s.get("direction") == "previous" and s.get("ok")}
        rows_by_index = result["rows"]
        for change in changes:
            after_step = (rows_by_index[change["row"]].get("after") or {}).get("step")
            if after_step in rebuilt and not change.get("annotations"):
                change["explained"] = "summary_sync"
        plan = batch.get("plan") or {}
        refs = {ref for change in changes for edit in change.get("annotations") or [] for ref in edit.get("refs") or []}
        refs |= {ref for row in rows_by_index for target in row.get("targets") or [] for kept in target.get("kept") or [] for ref in kept.get("refs") or []}
        items = plan.get("items") or {}
        payload.update(
            aligned_by=result["aligned_by"],
            harness=result["harness"],
            rows=rows_by_index,
            changes=changes,
            unplaced=result["unplaced"],
            residue=result["residue"],
            segments=segments,
            syncs=syncs,
            plan={"items": {ref: items[ref] for ref in sorted(refs) if ref in items}, "fates": plan.get("fates") or {}},
            gate=rewrite_review.gate(
                status=status, changes=changes, residue_items=result["residue"], syncs=syncs, verdicts=verdicts,
                warnings=settings.get("gate_warnings") or [],
            ),
        )
        if before_row is None:
            _gate_not_compared(payload["gate"], NO_ORIGINAL)
        return payload

    def _rewrite_neighbours(self, batch: dict[str, Any], sample_id: str, after_row: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """The other context segments of the sample's episode, and whether the compaction
        summary between this segment and its neighbours survived the rewrite."""
        if not after_row.get("group_key"):
            return [], []
        _, members = self.store.query_trajectories(
            reviewer=self.reviewer, collection=batch["rewritten_collection"], group_key=after_row["group_key"], sort="task", limit=200
        )
        threads = sorted(
            (m for m in members if (m.get("group_role") or "main") != "subagent"),
            key=lambda m: (m.get("segment") or 0, m.get("run_id") or ""),
        )
        segments = [{"sample_id": m["run_id"], "segment": m.get("segment"), "role": m.get("group_role") or "main", "current": m["run_id"] == sample_id} for m in threads]
        position = next((index for index, m in enumerate(threads) if m["run_id"] == sample_id), None)
        syncs: list[dict[str, Any]] = []
        if position is None:
            return segments, syncs
        originals = self.store.find_runs(batch["original_collection"], [m["run_id"] for m in threads])
        for direction, up, down in (("previous", position - 1, position), ("next", position, position + 1)):
            if up < 0 or down >= len(threads):
                continue
            up_row, down_row = threads[up], threads[down]
            if up_row["run_id"] not in originals or down_row["run_id"] not in originals:
                continue
            try:
                check = rewrite_review.summary_sync(
                    (self._load(originals[up_row["run_id"]]["id"])[1], self._load(originals[down_row["run_id"]]["id"])[1]),
                    (self._load(up_row["id"])[1], self._load(down_row["id"])[1]),
                )
            except (FileNotFoundError, KeyError, OSError, ValueError):
                continue
            if check is not None:
                syncs.append({"direction": direction, "from": up_row["run_id"], "to": down_row["run_id"], **check})
        return segments, syncs

    # -- rewrite batch overview, change queue, export ------------------------------------

    def _rewrite_summaries(self, batch: dict[str, Any], progress: Callable[..., None] | None = None) -> dict[str, dict[str, Any]]:
        """One compact summary per record (changes, residue, sync, status), recomputed only
        when a source changed. Verdicts are not in it: gates are worked out per request."""
        after = self.store.find_runs(batch["rewritten_collection"])
        counts = self.store.rewrite_annotation_counts(batch["id"])
        before = self.store.find_runs(batch["original_collection"], None) if after or counts else {}
        stored = self.store.rewrite_summaries(batch["id"])
        samples = sorted(set(after) | set(counts))
        out: dict[str, dict[str, Any]] = {}
        for done, sample in enumerate(samples, start=1):
            a, b = after.get(sample), before.get(sample)
            key = hashlib.sha256(json.dumps([(a or {}).get("fingerprint"), (b or {}).get("fingerprint"), (counts.get(sample) or {}).get("status")]).encode()).hexdigest()[:16]
            cached = stored.get(sample)
            if cached and cached[0] == key:
                out[sample] = cached[1]
                continue
            try:
                summary = _summarize_record(self.rewrite_record(batch["id"], sample))
            except (FileNotFoundError, OSError, ValueError) as error:
                summary = {"error": str(error)[:300], "changes": [], "residue": [], "syncs": [], "status": None, "missing": None}
            row = a or b or {}
            summary.update(group_key=row.get("group_key"), segment=row.get("segment"), role=row.get("group_role") or "main")
            self.store.put_rewrite_summary(batch["id"], sample, key, summary)
            out[sample] = summary
            if progress:
                progress(done=done, total=len(samples), message=sample)
        return out

    def _rewrite_gates(self, batch: dict[str, Any], summaries: dict[str, dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        verdicts: dict[str, dict[str, Any]] = {}
        for item in self.store.rewrite_verdicts(batch["id"], reviewer=self.reviewer):
            verdicts.setdefault(item["sample_id"], {})[item["key"]] = item
        warnings = (batch.get("settings") or {}).get("gate_warnings") or []
        gates = {
            sample: rewrite_review.gate(
                status=summary["status"] or ({"value": "missing"} if summary.get("missing") else None),
                changes=summary["changes"], residue_items=summary["residue"], syncs=summary["syncs"],
                verdicts=verdicts.get(sample, {}), warnings=warnings,
            )
            for sample, summary in summaries.items()
        }
        for sample, summary in summaries.items():
            # Nothing was compared: never let the record through on an empty change list.
            if summary.get("error"):
                _gate_not_compared(gates[sample], summary["error"])
            elif summary.get("original_missing") and not summary.get("missing"):
                _gate_not_compared(gates[sample], NO_ORIGINAL)
        return gates, verdicts

    def rewrite_overview(self, batch_id: str) -> dict[str, Any]:
        """Batch-wide funnel, distributions, verdict statistics and the record table."""
        batch = self._rewrite_batch(batch_id)
        summaries = self._rewrite_summaries(batch)
        gates, verdicts = self._rewrite_gates(batch, summaries)
        gate_warnings = set((batch.get("settings") or {}).get("gate_warnings") or [])
        funnel: dict[str, int] = {key: 0 for key in (
            "records", "rewritten", "missing_rewritten", "missing_original", "changes", "annotated", "unrecorded", "explained",
            "tool_changes", "step_changes", "warned", "residue_items", "residue_records", "sync_broken", "judged", "errors", "misses",
        )}
        statuses: dict[str, int] = {}
        decisions = {"include": 0, "review": 0, "exclude": 0}
        groups: dict[str, dict[str, dict[str, int]]] = {"category": {}, "warning": {}, "ref": {}, "kind": {}, "source": {}}
        error_types: dict[str, int] = {}
        warning_records: dict[str, set[str]] = {}
        records = []

        def tally(group: str, name: str, verdict: str | None) -> None:
            bucket = groups[group].setdefault(name, {"total": 0, "judged": 0, "correct": 0, "error": 0, "uncertain": 0})
            bucket["total"] += 1
            if verdict:
                bucket["judged"] += 1
                bucket[verdict] += 1

        for sample, summary in summaries.items():
            marks = verdicts.get(sample, {})
            gate = gates[sample]
            decisions[gate["decision"]] += 1
            funnel["records"] += 1
            funnel["rewritten" if not summary.get("missing") else "missing_rewritten"] += 1
            funnel["missing_original"] += bool(summary.get("original_missing"))
            status = (summary.get("status") or {}).get("value") or "—"
            statuses[status] = statuses.get(status, 0) + 1
            funnel["residue_items"] += len(summary["residue"])
            funnel["residue_records"] += bool(summary["residue"])
            funnel["sync_broken"] += any(sync.get("ok") is False for sync in summary["syncs"])
            funnel["misses"] += sum(1 for item in marks.values() if item["kind"] == "miss")
            judged = errors = 0
            for change in summary["changes"]:
                verdict = (marks.get(change["id"]) or {}).get("verdict")
                funnel["changes"] += 1
                annotations = change.get("annotations") or []
                if change["kind"] == "tool":
                    funnel["tool_changes"] += 1
                elif change["kind"] == "step":
                    funnel["step_changes"] += 1
                elif annotations:
                    funnel["annotated"] += 1
                elif change.get("explained"):
                    funnel["explained"] += 1
                else:
                    funnel["unrecorded"] += 1
                types = rewrite_review.warning_types(change)
                funnel["warned"] += bool(types)
                if verdict:
                    judged += 1
                    funnel["judged"] += 1
                if verdict == "error":
                    errors += 1
                    funnel["errors"] += 1
                    kind = (marks.get(change["id"]) or {}).get("error_type") or "other"
                    error_types[kind] = error_types.get(kind, 0) + 1
                tally("kind", change["kind"], verdict)
                tally("category", (annotations[0].get("category") if annotations else None) or ("（随摘要同步）" if change.get("explained") else "（流水线未记录）" if change["kind"] == "text" else "（结构变化）"), verdict)
                if annotations and annotations[0].get("source"):
                    tally("source", annotations[0]["source"], verdict)
                for warning in types:
                    tally("warning", warning, verdict)
                    if not verdict:
                        warning_records.setdefault(warning, set()).add(sample)
                for ref in {ref for edit in annotations for ref in edit.get("refs") or []}:
                    tally("ref", ref, verdict)
            records.append({
                "sample_id": sample, "group_key": summary.get("group_key"), "segment": summary.get("segment"), "role": summary.get("role"),
                "status": status, "steps": summary.get("steps"), "changes": len(summary["changes"]), "judged": judged, "errors": errors,
                "warned": sum(1 for change in summary["changes"] if rewrite_review.warning_types(change)),
                "residue": len(summary["residue"]), "gate": gate["decision"], "reason": gate["reasons"][0]["text"] if gate["reasons"] else "",
                "error": summary.get("error"),
            })
        records.sort(key=lambda r: (r["group_key"] or r["sample_id"], r["segment"] or 0, r["sample_id"]))
        # What each warning type would hold back if it were in the gate list.
        warning_impact = {name: len(samples) for name, samples in warning_records.items()}
        plan = (batch.get("plan") or {}).get("items") or {}
        ranked = lambda group, limit: sorted(groups[group].items(), key=lambda item: (-item[1]["total"], item[0]))[:limit]  # noqa: E731
        return {
            "batch": {key: value for key, value in batch.items() if key != "plan"} | {"plan_items": len(plan)},
            "funnel": funnel,
            "statuses": statuses,
            "decisions": decisions,
            "groups": {
                "category": ranked("category", 30), "warning": ranked("warning", 30), "kind": ranked("kind", 5),
                "source": ranked("source", 20), "ref": [(ref, counts, plan.get(ref)) for ref, counts in ranked("ref", 25)],
            },
            "error_types": error_types,
            "gate_warnings": sorted(gate_warnings),
            "warning_impact": warning_impact,
            "records": records,
        }

    def rewrite_changes(
        self,
        batch_id: str,
        *,
        status: str = "unjudged",
        category: str | None = None,
        warning: str | None = None,
        kind: str | None = None,
        source: str | None = None,
        ref: str | None = None,
        recorded: str | None = None,
        sample: str | None = None,
        offset: int = 0,
        limit: int = 40,
    ) -> dict[str, Any]:
        """Changes across the batch, riskiest first: warnings the gate holds on, other
        warnings, changes the pipeline did not record, then the rest."""
        batch = self._rewrite_batch(batch_id)
        summaries = self._rewrite_summaries(batch)
        _, verdicts = self._rewrite_gates(batch, summaries)
        gate_warnings = set((batch.get("settings") or {}).get("gate_warnings") or [])
        items = []
        facets: dict[str, dict[str, int]] = {"category": {}, "warning": {}, "kind": {}, "source": {}}
        for order, (sample_id, summary) in enumerate(sorted(summaries.items(), key=lambda item: (item[1].get("group_key") or item[0], item[1].get("segment") or 0, item[0]))):
            marks = verdicts.get(sample_id, {})
            for position, change in enumerate(summary["changes"]):
                annotations = change.get("annotations") or []
                types = rewrite_review.warning_types(change)
                first = annotations[0] if annotations else {}
                name = first.get("category") or ("（随摘要同步）" if change.get("explained") else "（流水线未记录）" if change["kind"] == "text" else "（结构变化）")
                for facet, values in (("category", [name]), ("warning", types), ("kind", [change["kind"]]), ("source", [first["source"]] if first.get("source") else [])):
                    for value in values:
                        facets[facet][value] = facets[facet].get(value, 0) + 1
                verdict = marks.get(change["id"])
                if status == "unjudged" and verdict or status == "judged" and not verdict:
                    continue
                if status in {"correct", "error", "uncertain"} and (verdict or {}).get("verdict") != status:
                    continue
                if category and name != category or warning and warning not in types or kind and change["kind"] != kind:
                    continue
                if source and first.get("source") != source or ref and not any(ref in (edit.get("refs") or []) for edit in annotations):
                    continue
                if recorded == "yes" and not annotations or recorded == "no" and (annotations or change["kind"] != "text" or change.get("explained")):
                    continue
                if sample and sample_id != sample:
                    continue
                risk = 3 if types & gate_warnings else 2 if types else 1 if change["kind"] == "text" and not annotations and not change.get("explained") else 0
                items.append({**change, "sample_id": sample_id, "category": name, "risk": risk, "verdict": verdict, "order": (order, position)})
        items.sort(key=lambda item: (-item["risk"], item["order"]))
        page = items[max(0, offset) : max(0, offset) + max(1, min(200, limit))]
        plan = (batch.get("plan") or {}).get("items") or {}
        refs = {ref for item in page for edit in item.get("annotations") or [] for ref in edit.get("refs") or []}
        for item in page:
            item.pop("order", None)
        return {
            "total": len(items),
            "offset": offset,
            "items": page,
            "facets": {key: sorted(values.items(), key=lambda pair: -pair[1]) for key, values in facets.items()},
            "plan": {ref: plan[ref] for ref in refs if ref in plan},
            "fates": (batch.get("plan") or {}).get("fates") or {},
            "gate_warnings": sorted(gate_warnings),
        }

    def set_rewrite_settings(self, batch_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        batch = self._rewrite_batch(batch_id)
        warnings = fields.get("gate_warnings")
        if not isinstance(warnings, list) or not all(isinstance(item, str) and 0 < len(item) <= 80 for item in warnings):
            raise ValueError("gate_warnings must be a list of warning names")
        settings = {**(batch.get("settings") or {}), "gate_warnings": sorted(set(warnings))}
        self.store.set_rewrite_settings(batch_id, settings)
        return settings

    def export_rewrite_batch(self, batch_id: str, name: str, progress: Callable[..., None] | None = None) -> dict[str, Any]:
        """Into the export root: the rewritten lines of records the gate lets in (byte for
        byte), the chains to rerun, the verdicts and a manifest."""
        batch = self._rewrite_batch(batch_id)
        if not EXPORT_NAME.fullmatch(name or ""):
            raise ValueError("export name: letters, digits, '.', '_' or '-'")
        target = EXPORT_ROOT / name
        if target.exists():
            raise ValueError(f"{target} already exists")
        summaries = self._rewrite_summaries(batch, progress)
        gates, verdicts = self._rewrite_gates(batch, summaries)
        rows = self.store.find_runs(batch["rewritten_collection"])
        target.mkdir(parents=True)
        written = skipped = 0
        rerun: set[str] = set()
        with (target / "accepted.jsonl").open("wb") as handle:
            for sample, gate in sorted(gates.items()):
                if gate["decision"] == "exclude":
                    rerun.add(re.sub(r"_context_\d+$", "", sample))
                if gate["decision"] != "include" or sample not in rows:
                    continue
                full = self.store.get_trajectory(rows[sample]["id"]) or {}
                locator = full.get("locator") or {}
                if "offset" not in locator:
                    skipped += 1
                    continue
                with open(full["path"], "rb") as source:
                    source.seek(int(locator["offset"]))
                    line = source.readline()
                handle.write(line if line.endswith(b"\n") else line + b"\n")
                written += 1
        (target / "rerun_chains.txt").write_text("".join(chain + "\n" for chain in sorted(rerun)), encoding="utf-8")
        with (target / "verdicts.jsonl").open("w", encoding="utf-8") as handle:
            for sample, marks in sorted(verdicts.items()):
                for item in marks.values():
                    handle.write(json.dumps(item, ensure_ascii=False) + "\n")
        decisions = {key: sum(1 for gate in gates.values() if gate["decision"] == key) for key in ("include", "review", "exclude")}
        manifest = {
            "batch": batch_id, "original": batch["original_collection"], "rewritten": batch["rewritten_collection"],
            "settings": batch.get("settings"), "decisions": decisions, "accepted_written": written, "accepted_not_copyable": skipped,
            "rerun_chains": len(rerun), "reviewer": self.reviewer, "exported_at": now(),
        }
        (target / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {"path": str(target), **manifest}

    def start_rewrite_export(self, batch_id: str, name: str) -> dict[str, Any]:
        self._rewrite_batch(batch_id)
        return self.jobs.start("rewrite-export", lambda progress: self.export_rewrite_batch(batch_id, name, progress))

    def start_rewrite_scan(self, batch_id: str) -> dict[str, Any]:
        batch = self._rewrite_batch(batch_id)
        return self.jobs.start("rewrite-scan", lambda progress: {"records": len(self._rewrite_summaries(batch, progress))})

    def save_rewrite_verdict(self, batch_id: str, sample_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        """A verdict on a change, a residue item, a missed spot or the whole record (with
        `delete` set, remove the verdict under `key`), and the record's gate after it."""
        self._rewrite_batch(batch_id)
        key = str(fields.get("key") or "")
        if fields.get("delete"):
            if not key:
                raise ValueError("key is required")
            self.store.delete_rewrite_verdict(batch_id, sample_id, key, self.reviewer)
            return {"deleted": key, "gate": self.rewrite_record(batch_id, sample_id)["gate"]}
        saved = self._save_rewrite_verdict(batch_id, sample_id, key, fields)
        return {"verdict": saved, "gate": self.rewrite_record(batch_id, sample_id)["gate"]}

    def _save_rewrite_verdict(self, batch_id: str, sample_id: str, key: str, fields: dict[str, Any]) -> dict[str, Any]:
        kind = fields.get("kind")
        verdict = fields.get("verdict")
        if kind not in rewrite_review.VERDICTS or verdict not in rewrite_review.VERDICTS[kind]:
            raise ValueError(f"verdict {verdict!r} is not valid for {kind!r}")
        prefixes = {"change": ("e:", "h:", "t:", "s:"), "residue": ("r:",), "record": ("record",), "miss": ("m:",)}
        if kind == "miss" and not key:
            key = "m:" + uuid.uuid4().hex[:12]
        if not key.startswith(prefixes[kind]) or len(key) > 300:
            raise ValueError(f"key {key!r} does not name a {kind}")
        error_type = fields.get("error_type") or None
        allowed = rewrite_review.ERROR_TYPES if kind == "change" else rewrite_review.MISS_TYPES if kind == "miss" else {}
        if error_type is not None and error_type not in allowed:
            raise ValueError(f"unknown type {error_type!r}")
        if kind == "change" and verdict == "error" and error_type is None:
            raise ValueError("an error needs a type")
        note = str(fields.get("note") or "").strip()[:2000] or None
        if error_type == "other" and not note:
            raise ValueError("type 'other' needs a note")
        detail = None
        if kind == "miss":
            raw = fields.get("detail") if isinstance(fields.get("detail"), dict) else {}
            if not isinstance(raw.get("step"), int):
                raise ValueError("a missed spot needs the step it is in")
            detail = {"step": raw["step"], "field": str(raw.get("field") or "text")[:20], "quote": str(raw.get("quote") or "")[:2000]}
        return self.store.save_rewrite_verdict(
            batch_id, sample_id, key, self.reviewer,
            {"kind": kind, "verdict": verdict, "error_type": error_type, "note": note, "detail": detail},
        )

    # -- export -------------------------------------------------------------------------

    def export_rows(self, filters: dict[str, Any]) -> list[dict[str, Any]]:
        """Every trajectory matching library filters; in episode view, every member of
        each matching episode (segments and subagents are samples of their own)."""
        filters = {key: value for key, value in filters.items() if key not in {"offset", "limit", "sort"}}
        _, rows = self.store.query_trajectories(reviewer=self.reviewer, sort="task", limit=None, **filters)
        if not filters.get("episodes"):
            return rows
        members: list[dict[str, Any]] = []
        seen: set[str] = set()
        for head in rows:
            if head.get("group_key"):
                _, group = self.store.query_trajectories(
                    reviewer=self.reviewer, collection=head["collection"], group_key=head["group_key"], sort="episode", limit=None
                )
            else:
                group = [head]
            for row in group:
                if row["id"] not in seen:
                    seen.add(row["id"])
                    members.append(row)
        return members

    def export(self, filters: dict[str, Any], target: Path, mode: str, progress: Callable[..., None] | None = None) -> dict[str, Any]:
        rows = self.export_rows(filters)
        if not rows:
            raise ValueError("no trajectories match these filters")
        return exporter.export(rows, target, mode=mode, load_run=lambda trajectory_id: self._load(trajectory_id, cache=False)[1], filters=filters, progress=progress)

    def start_export(self, filters: dict[str, Any], name: str, mode: str) -> dict[str, Any]:
        """Export into a new folder under the export root (the browser never picks a path)."""
        name = (name or "").strip()
        if not name or not EXPORT_NAME.fullmatch(name):
            raise ValueError("export name may only use letters, digits, '.', '_' and '-'")
        target = EXPORT_ROOT / name
        if target.exists():
            raise ValueError(f"{target} already exists")
        return self.jobs.start("export", lambda progress: self.export(filters, target, mode, progress))

    # -- explorer -----------------------------------------------------------------------

    def explore(self, collections: list[str]) -> dict[str, Any]:
        """Tool usage and error templates per collection (every trajectory, subagents
        included), side by side when two collections are given."""
        names = [None if name in ("", "*") else name for name in collections] or [None]
        return {
            "collections": [
                {"collection": name, **explorer.summarize_collection(self.store.all_trajectories(name, columns=explorer.COLUMNS))}
                for name in names[:2]
            ]
        }

    # -- search -------------------------------------------------------------------------

    def search_steps(self, query: str, collection: str | None = None, limit: int = 60) -> dict[str, Any]:
        """Steps whose text matches every term of `query`, grouped by trajectory."""
        match = search.match_expression(query or "")
        if match is None:
            raise ValueError("query must contain a word")
        limit = max(1, min(200, limit))
        hits = self.store.search_steps(match, collection, limit)
        terms = search.query_terms(query)
        groups: dict[str, dict[str, Any]] = {}
        for hit in hits:
            group = groups.get(hit["trajectory_id"])
            if group is None:
                row = self.store.get_trajectory(hit["trajectory_id"])
                if row is None:
                    continue
                group = groups[hit["trajectory_id"]] = {"trajectory": self._list_item(row), "hits": []}
            group["hits"].append(hit)
        # Snippets need the transcript: parse only the best-ranked trajectories, several at
        # a time. Each load reads and parses a whole sample (several MB when it carries
        # screenshots); one after the other, the reads alone took seconds on a network disk.
        wanted = list(groups)[:SNIPPET_TRAJECTORIES]
        if len(wanted) > 1:
            with ThreadPoolExecutor(max_workers=min(8, len(wanted))) as pool:
                runs = dict(zip(wanted, pool.map(self._snippet_run, wanted)))
        else:
            runs = {tid: self._snippet_run(tid) for tid in wanted}
        results = []
        for trajectory_id, group in groups.items():
            run = runs.get(trajectory_id)
            messages: dict[int, dict[str, Any]] = {}
            for message in run.messages if run else []:
                messages.setdefault(message["step"], message)
            found = []
            for hit in group["hits"]:
                message = messages.get(hit["step"])
                found.append({
                    "step": hit["step"],
                    "role": message["role"] if message else None,
                    "snippet": search.snippet(message, terms) if message else None,
                })
            found.sort(key=lambda item: item["step"])
            results.append({"trajectory": group["trajectory"], "hits": found})
        return {"query": query, "terms": terms, "hits": len(hits), "limited": len(hits) >= limit, "results": results, "snippets_for": SNIPPET_TRAJECTORIES}

    def _snippet_run(self, trajectory_id: str) -> NormalizedRun | None:
        try:
            return self._load(trajectory_id, cache=False)[1]
        except (FileNotFoundError, KeyError, ValueError, OSError):
            return None

    def start_reindex(self, collection: str) -> dict[str, Any]:
        """Re-import every source of a collection (after an upgrade added index fields)."""
        sources = [item for item in self.store.list_sources() if item["collection"] == collection]
        if not sources:
            raise ValueError(f"no sources in collection {collection!r}")

        def work(progress: Callable[..., None]) -> dict[str, Any]:
            done, errors = 0, []
            for index, item in enumerate(sources, start=1):
                progress(done=index - 1, total=len(sources), message=Path(item["path"]).name)
                if not item["available"]:
                    errors.append({"path": item["path"], "error": "source no longer exists"})
                    continue
                try:
                    done += self.import_path(item["path"], collection)["trajectories"]
                except ValueError as error:
                    errors.append({"path": item["path"], "error": str(error)[:300]})
            return {"trajectories": done, "errors": errors}

        return self.jobs.start("reindex", work)

    # -- listing ------------------------------------------------------------------------

    def list_collections(self, *, sources: bool = False) -> dict[str, Any]:
        """The sidebar's data. `sources` adds every registered source with whether its path
        still exists: one stat per source (hundreds, often on a network disk), so the page,
        which does not show them, does not ask for it; the `list` command does."""
        payload = {
            "collections": self.store.collections(self.reviewer),
            "jev_available": self.analyzer.available(),
            "reviewer": self.reviewer,
        }
        if sources:
            payload["sources"] = self.store.list_sources()
        return payload

    def list_trajectories(self, **filters: Any) -> dict[str, Any]:
        total, rows = self.store.query_trajectories(reviewer=self.reviewer, **filters)
        return {"total": total, "items": [self._list_item(row) for row in rows]}

    def _list_item(self, row: dict[str, Any]) -> dict[str, Any]:
        item = {
            key: value for key, value in row.items()
            if key not in {"signals", "instruction", "fingerprint", "locator", "tool_stats", "error_templates", "spawn_calls"}
        }
        if isinstance(row.get("readiness"), dict):
            # The list only needs the verdict and issue keys; the reader loads the rest.
            item["readiness"] = {
                "ready": row["readiness"].get("ready"),
                "tokens": row["readiness"].get("tokens"),
                "trained_share": row["readiness"].get("trained_share"),
                "issues": [{"key": i["key"], "severity": i["severity"]} for i in row["readiness"].get("issues", [])],
            }
        if isinstance(row.get("jev_summary"), dict):
            # The library's chips and claim check read these. The whole summary (every flagged
            # step, phase counts, ...) was most of a list page; it stays in the index.
            item["jev_summary"] = {key: row["jev_summary"][key] for key in LIST_JEV_KEYS if key in row["jev_summary"]}
        return item

    def _episodes(self, collection: str | None) -> tuple[list[dict[str, Any]], dict[str, str]]:
        """Episode head rows with episode-wide steps / errors / flags, plus a map from
        every trajectory id to its episode head (so a review on any segment counts)."""
        rows = self.store.all_trajectories(collection, columns=SUMMARY_COLUMNS)
        heads: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            if row.get("episode_head"):
                heads[(row["collection"], row.get("group_key") or row["id"])] = row
        head_of: dict[str, str] = {}
        for row in rows:
            head = heads.get((row["collection"], row.get("group_key") or row["id"]))
            head_of[row["id"]] = head["id"] if head else row["id"]
        episodes = []
        for row in heads.values():
            summary = row.get("episode") or {}
            if summary:
                row = {**row, "steps": summary.get("steps", row.get("steps")),
                       "tool_errors": summary.get("tool_errors", row.get("tool_errors")),
                       "tokens": summary.get("tokens", row.get("tokens")),
                       "flags": summary.get("flags", row.get("flags"))}
            episodes.append(row)
        return episodes, head_of

    # -- one trajectory -----------------------------------------------------------------

    def get_trajectory(self, trajectory_id: str, *, timeline: bool = False) -> dict[str, Any]:
        row, run = self._load(trajectory_id)
        payload = run.summary_dict()
        payload.pop("tools", None)
        if not timeline:
            # No view draws it (about 0.5 MB at 3,000 steps); the Jev export asks for it.
            payload.pop("timeline", None)
        # Tool definitions are for the rewrite review; the reader does not need them.
        payload["meta"] = {key: value for key, value in (run.meta or {}).items() if key != "tool_specs"}
        payload["id"] = trajectory_id
        # The index row may carry a title / task inherited from the group's first segment.
        payload["title"] = row.get("title") or run.title
        if not (payload["task"] or {}).get("instruction") and row.get("instruction"):
            payload["task"] = {**(payload["task"] or {}), "instruction": row["instruction"], "inherited": True}
        payload["collection"] = row["collection"]
        payload["signals"] = row["signals"]
        payload["readiness"] = row.get("readiness") or readiness.check(run)
        # Rows imported before harness.py have no trace in their signals; compute it here.
        payload["harness"] = (row["signals"].get("values") or {}).get("harness") or harness.trace(run)
        # A later context segment continues this trajectory: end-of-run readings (no check
        # after the last edit, polish tail) do not apply here.
        payload["continues"] = "no_verify" in (row["signals"].get("suppressed") or [])
        base = harness.base_agent(run)
        payload["tool_index"] = [
            {
                "id": tool["id"],
                "step": tool["step"],
                "name": tool["name"],
                "layer": signals.harness_layer(tool, base),
                "is_error": bool((tool.get("result") or {}).get("is_error")),
                "mutation": signals.is_mutation(tool),
                "images": len((tool.get("result") or {}).get("images") or []),
            }
            for tool in run.tools
        ]
        payload["step_index"] = [
            {
                "step": m["step"],
                "role": m["role"],
                "tools": len(m["tools"]),
                "error": any((t.get("result") or {}).get("is_error") for t in m["tools"]),
                "layer": m.get("layer"),
                "chars": len(m.get("text") or "") + len(m.get("thinking") or ""),
                "t": m.get("offset_ms"),
                # Prompt size before this step: measured when the source logs usage.
                "context": m["context_tokens"] if isinstance(m.get("context_tokens"), int) else m.get("context_estimate"),
                "context_measured": isinstance(m.get("context_tokens"), int),
                "compaction": bool(m.get("compaction")),
                "tokens": step_tokens(m),
            }
            for m in run.messages
        ]
        payload["review"] = self.store.get_review(trajectory_id, self.reviewer)
        payload["same_task"] = self._related(row, "task_key") if row.get("task_key") else []
        payload["jev"] = self._cached_jev(trajectory_id, row)
        payload["jev_available"] = self.analyzer.available()
        payload["v4_reward"] = self.v4_reward_for(row)
        return payload

    # -- v4 rewards (slides-v4 scorer output) -------------------------------------------

    def import_v4_reward(self, root: str, label: str, runs_root: str) -> dict[str, Any]:
        """Index a scoring root's `work/<task>/reward.json` under `label`, replacing that
        label's earlier rows. Trajectory rows and reviews are never touched: rewards are
        matched to trajectories at read time by task id + source-path prefix."""
        label = (label or "").strip()
        if not label:
            raise ValueError("label is required")
        supplied = Path(root).expanduser()
        if not supplied.is_absolute():
            raise ValueError("Path must be absolute")
        base = supplied.resolve()
        if not base.is_dir():
            raise ValueError(f"Path does not exist: {base}")
        prefix = (runs_root or "").strip()
        if not prefix.startswith("/"):
            raise ValueError("runs_root must be an absolute path prefix")
        # Trajectory paths are stored resolved; resolve the prefix too when it exists here.
        prefix_path = Path(prefix).expanduser()
        prefix = str(prefix_path.resolve() if prefix_path.exists() else prefix_path).rstrip("/")
        if not prefix:
            raise ValueError("runs_root must name a directory below /: the root matches no trajectory")
        rows, errors = v4_reward.read_root(base, prefix)
        replaced = self.store.replace_v4_rewards(label, rows)
        matched = sum(1 for row in rows if self._v4_matches(row["task_id"], prefix))
        return {
            "label": label, "root": str(base), "runs_root": prefix, "decks": len(rows), "replaced": replaced,
            "masked": sum(1 for row in rows if row["masked"]), "matched_decks": matched, "errors": errors,
        }

    def import_rl_run(
        self,
        run_root: str,
        collection: str,
        steps: list[int] | None = None,
        progress: Callable[..., None] | None = None,
        *,
        gap_seconds: float = 3600.0,
        first_step: int = 1,
    ) -> dict[str, Any]:
        """Index the rollouts of an RL run (optionally only some steps) as `collection`, and
        each rollout's own sandbox reward under the label of the same name."""
        supplied = Path(run_root).expanduser()
        if not supplied.is_absolute():
            raise ValueError("Path must be absolute")
        base = supplied.resolve()
        name = (collection or "").strip()
        if not name:
            raise ValueError("collection is required")
        scan = v4_reward.scan_rl_run(
            base,
            set(steps) if steps else None,
            gap_seconds=gap_seconds,
            first_step=first_step,
        )
        rows = scan["rows"]
        trials = scan["trials"]
        errors = list(scan["errors"])
        if not trials:
            raise ValueError(f"No rollouts found under {base}/episodes" + (f" for steps {sorted(steps)}" if steps else ""))
        report: dict[str, Any] = {
            "collection": name,
            "run": str(base),
            "layout": scan["layout"],
            "steps": sorted(steps) if steps else None,
            "trajectories": 0,
            "errors": errors,
        }
        if scan["batches"]:
            report["batches"] = scan["batches"]
        if scan["layout"] == "timestamp_batches" or scan["unfinished"]:
            report["unfinished"] = len(scan["unfinished"])
            report["unfinished_episodes"] = scan["unfinished"]
        if scan["unrecognized"]:
            report["unrecognized_episodes"] = scan["unrecognized"]
        for index, (ep_name, trial) in enumerate(trials, start=1):
            if progress:
                progress(done=index - 1, message=f"{index}/{len(trials)} {ep_name}")
            adapter = adapter_registry.detect(trial)
            if adapter is None:
                errors.append({"task_id": ep_name, "error": "not a Harbor trial (missing result.json or trajectory.json)"})
                continue
            try:
                indexed = self._index_source(adapter, trial, name, None, 0)
            except Exception as error:
                errors.append({"task_id": ep_name, "error": str(error)[:300]})
                continue
            if not indexed:
                errors.append({"task_id": ep_name, "error": "source yielded 0 trajectories (unrecognized or empty trajectory.json)"})
                continue
            report["trajectories"] += len(indexed)
        self.store.rebuild_episodes(name)
        self.store.prune_step_text()
        report["replaced_rewards"] = self.store.replace_v4_rewards(name, rows)
        report["rewards"] = len(rows)
        report["masked"] = sum(1 for row in rows if row["masked"])
        report["matched_rewards"] = sum(1 for row in rows if self._v4_matches(row["task_id"], row["runs_root"]))
        return report

    def _v4_matches(self, task_id: str, prefix: str) -> bool:
        return any(
            item["path"] == prefix or item["path"].startswith(prefix.rstrip("/") + "/")
            for item in self.store.trajectories_for_task(task_id)
        )

    def v4_rewards(self) -> dict[str, Any]:
        return {"labels": self.store.v4_labels()}

    def v4_reward_for(self, row: dict[str, Any]) -> dict[str, Any] | None:
        reward = self.store.v4_reward_for(row.get("task_id"), row.get("path") or "")
        if reward is None:
            return None
        # The reader needs neither server paths for stills (it asks the stills endpoint)
        # nor the work dir; keep the reward.json path for reference.
        reward.pop("work_dir", None)
        return reward

    def resolve_v4_still(self, label: str, task_id: str, relative: str) -> Path:
        """A still under that reward's own work dir; any other path is refused."""
        reward = self.store.v4_reward(label, task_id)
        if reward is None:
            raise KeyError(f"{label}/{task_id}")
        candidate = Path(relative)
        if not relative or candidate.is_absolute() or ".." in candidate.parts:
            raise PermissionError("Still path must be relative to the reward's work dir")
        if candidate.suffix.lower() not in v4_reward.STILL_SUFFIXES:
            raise PermissionError("Only still images can be served")
        root = Path(reward["work_dir"]).resolve()
        resolved = (root / candidate).resolve()
        if not resolved.is_relative_to(root):
            raise PermissionError("Still is outside the reward's work dir")
        if not resolved.is_file():
            raise FileNotFoundError(relative)
        return resolved

    # -- task x collection matrix -------------------------------------------------------

    def matrix(self, collections: list[str] | None = None) -> dict[str, Any]:
        """Each task (row) against each collection (column): every episode of that task in
        that collection, newest import first, with its v4 reward when it has one.

        Tasks are matched across collections by `task_key`, which the adapters set at import
        to "id:<task id>" or, without a task id, "h:<hash of the instruction's opening>". A
        row with no task_key (no task id and no instruction) cannot be matched: it is left out
        of the rows and counted per column as `unkeyed`, so nothing disappears silently.

        Without `collections`, the columns are every collection that shares at least one task
        with another collection (the checkpoints of one benchmark); collections that share
        nothing (Claude Code sessions, a one-off import) would only add empty columns.
        """
        given = collections is not None
        names = list(dict.fromkeys(name for name in (collections or []) if name)) if given else self.store.collections_sharing_tasks()
        position = {name: index for index, name in enumerate(names)}
        columns = [
            {"name": name, "episodes": 0, "tasks": 0, "unkeyed": 0, "rewarded": 0, "scored": 0, "masked": 0,
             "top_tier": 0, "r_mean": None, "tiers": {str(tier): 0 for tier in range(5)}, "_r": []}
            for name in names
        ]
        tasks: dict[str, dict[str, Any]] = {}
        for row in self.store.matrix_rows(names):
            column = columns[position[row["collection"]]]
            column["episodes"] += 1
            reward = None
            if row.get("v4_label"):
                masked = bool(row.get("v4_masked")) or row.get("v4_r") is None
                is_top = bool(row.get("v4_is_top")) if not masked else False
                reward = {
                    "R": None if masked else row["v4_r"], "tier": row.get("v4_tier"), "tier_name": row.get("v4_tier_name"),
                    "scorer": row.get("v4_scorer"), "is_top": is_top,
                    "masked": masked, "label": row["v4_label"], "task_id": row.get("v4_task_id"), "still": row.get("v4_still"),
                }
                column["rewarded"] += 1
                if masked:
                    column["masked"] += 1
                else:
                    column["scored"] += 1
                    if is_top:
                        column["top_tier"] += 1
                    column["_r"].append(row["v4_r"])
                    tier = row.get("v4_tier")
                    if tier is not None:
                        key = str(max(0, min(4, int(tier))))
                        column["tiers"][key] += 1
            if not row.get("task_key"):
                column["unkeyed"] += 1
                continue
            task = tasks.get(row["task_key"])
            if task is None:
                task = tasks[row["task_key"]] = {
                    "task_key": row["task_key"], "task_id": row.get("task_id"), "title": None,
                    "cells": [[] for _ in names], "_titles": {},
                }
            task["_titles"].setdefault(position[row["collection"]], row.get("title"))
            task["cells"][position[row["collection"]]].append({
                "id": row["id"], "steps": row.get("steps"), "tool_errors": row.get("tool_errors"),
                "duration_ms": row.get("duration_ms"), "outcome_status": row.get("outcome_status") or "unknown",
                "reward": reward,
            })
        # Every collection has episode heads, so a name with none is not in the index.
        unknown = [column["name"] for column in columns if not column["episodes"]]
        if unknown:
            raise ValueError("unknown collection: " + ", ".join(unknown))
        rows = []
        for task in tasks.values():
            titles = task.pop("_titles")
            # The title the first column (in the order asked for) gives; it can differ between
            # collections only when the instructions differ.
            task["title"] = next((titles[i] for i in sorted(titles) if titles[i]), None) or task["task_id"] or task["task_key"]
            # Spread and tier difference compare each cell's best scored attempt.
            best = [
                max((a["reward"] for a in cell if a["reward"] and not a["reward"]["masked"]), key=lambda r: r["R"], default=None)
                for cell in task["cells"]
            ]
            scored = [reward for reward in best if reward]
            task["spread"] = round(max(r["R"] for r in scored) - min(r["R"] for r in scored), 4) if len(scored) >= 2 else None
            task["tiers_differ"] = len({r["tier"] for r in scored}) > 1
            for index, cell in enumerate(task["cells"]):
                if cell:
                    columns[index]["tasks"] += 1
            rows.append(task)
        rows.sort(key=lambda task: (str(task["title"]).casefold(), task["task_key"]))
        for column in columns:
            values = column.pop("_r")
            column["r_mean"] = round(sum(values) / len(values), 4) if values else None
        return {
            "rule": "given" if given else "shared",
            "collections": columns,
            "tasks": rows,
            "shared_tasks": sum(1 for task in rows if sum(1 for cell in task["cells"] if cell) >= 2),
        }

    def _related(self, row: dict[str, Any], column: str) -> list[dict[str, Any]]:
        # Other attempts at the same task, one row per episode, across all collections.
        # Current collection first, then sorted by scored R descending (masked next, unscored last).
        _, rows = self.store.query_trajectories(
            reviewer=self.reviewer, **{column: row[column]}, episodes=True, sort="task", limit=200
        )
        related: list[dict[str, Any]] = []
        for item in rows:
            if item["id"] == row["id"]:
                continue
            if row.get("group_key") and item.get("group_key") == row["group_key"]:
                continue
            has_v4 = bool(item.get("v4_label"))
            masked = bool(item.get("v4_masked")) or item.get("v4_r") is None if has_v4 else False
            related.append(
                {
                    "id": item["id"],
                    "title": item["title"],
                    "run_id": item["run_id"],
                    "rollout_name": practice.rollout_name_of(item),
                    "group_role": item.get("group_role"),
                    "segment": item.get("segment"),
                    "model": item.get("model"),
                    "collection": item.get("collection"),
                    "same_collection": item.get("collection") == row.get("collection"),
                    "outcome_status": item.get("v4_status") or item.get("outcome_status"),
                    "steps": item.get("steps"),
                    "reviewed": item.get("reviewed_at") is not None,
                    "v4_label": item.get("v4_label"),
                    "v4_tier": item.get("v4_tier"),
                    "v4_tier_name": item.get("v4_tier_name"),
                    "v4_r": None if (has_v4 and masked) else item.get("v4_r"),
                    "v4_masked": masked if has_v4 else None,
                    "v4_status": item.get("v4_status"),
                    "v4_scorer": item.get("v4_scorer"),
                    "v4_is_top": item.get("v4_is_top"),
                }
            )
        related.sort(
            key=lambda entry: (
                0 if entry["same_collection"] else 1,
                0 if (entry["v4_label"] and not entry["v4_masked"] and entry["v4_r"] is not None) else (1 if entry["v4_label"] else 2),
                -(float(entry["v4_r"]) if (entry["v4_label"] and not entry["v4_masked"] and entry["v4_r"] is not None) else -1.0),
                entry["rollout_name"],
                entry["id"],
            )
        )
        return related

    def get_episode(self, trajectory_id: str) -> dict[str, Any]:
        """The episode tree: main trajectory and context segments in order (with
        placeholders for segments missing from the import), and each subagent attached to
        the step of the call that launched it."""
        row = self.store.get_trajectory(trajectory_id)
        if row is None:
            raise KeyError(trajectory_id)
        if not row.get("group_key"):
            members = [row]
        else:
            _, members = self.store.query_trajectories(
                reviewer=self.reviewer, collection=row["collection"], group_key=row["group_key"], sort="task", limit=1000
            )
        order = {"main": 0, "segment": 1, "subagent": 2}
        members.sort(key=lambda r: (order.get(r.get("group_role") or "main", 0), r.get("segment") or 0, r.get("run_id") or ""))
        threads = [m for m in members if (m.get("group_role") or "main") != "subagent"]
        subagents = [m for m in members if (m.get("group_role") or "main") == "subagent"]

        # Find the launching call of each subagent from the calls recorded at import: by
        # call id (Claude, SFT) or by the child's thread key on the call (Codex, ATIF).
        by_call: dict[str, dict[str, Any]] = {}
        by_spawned: dict[str, dict[str, Any]] = {}
        for candidate in members:
            for call in candidate.get("spawn_calls") or []:
                link = {"trajectory_id": candidate["id"], "step": call["step"], "tool": call["tool"], "call_id": call["call_id"]}
                by_call.setdefault(call["call_id"], link)
                if call.get("spawned"):
                    by_spawned.setdefault(call["spawned"], link)
        spawns: dict[str, dict[str, Any]] = {}
        for child in subagents:
            link = by_call.get(child.get("parent_call_id") or "") or by_spawned.get(child.get("self_key") or "")
            if link is not None and link["trajectory_id"] != child["id"]:
                spawns[child["id"]] = link

        def node(item: dict[str, Any]) -> dict[str, Any]:
            extra = item.get("extra") or {}
            return {
                "id": item["id"],
                "run_id": item.get("run_id"),
                "title": item.get("title"),
                "role": item.get("group_role") or "main",
                "segment": item.get("segment"),
                "steps": item.get("steps"),
                "tool_errors": item.get("tool_errors"),
                "outcome_status": item.get("outcome_status"),
                "flags": item.get("flags") or [],
                "subagent_type": extra.get("subagent_type"),
                "description": extra.get("description"),
                "context_reason": extra.get("context_reason"),
                "spawn": spawns.get(item["id"]),
                "reviewed": item.get("reviewed_at") is not None,
                "current": item["id"] == trajectory_id,
            }

        lanes: list[dict[str, Any]] = []
        numbers = [t.get("segment") for t in threads]
        expected = 1
        for thread in threads:
            number = thread.get("segment")
            while number and expected < number:
                lanes.append({"missing": True, "segment": expected})
                expected += 1
            lanes.append(node(thread))
            expected = (number or expected) + 1
        head = next((m for m in members if m.get("episode_head")), members[0])
        return {
            "key": row.get("group_key"),
            "head_id": head["id"],
            "head_missing": not threads,
            "summary": head.get("episode"),
            "threads": lanes,
            "subagents": [node(item) for item in subagents],
            "segment_numbers": [n for n in numbers if n],
        }

    def get_messages(
        self,
        trajectory_id: str,
        *,
        roles: set[str] | None = None,
        tool: str | None = None,
        search: str | None = None,
        steps: set[int] | None = None,
        offset: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        _, run = self._load(trajectory_id)
        selected: list[dict[str, Any]] = []
        query = (search or "").casefold()
        searchable = self._search_text(trajectory_id, run) if query else {}
        for message in run.messages:
            if steps is not None:
                if message["step"] not in steps:
                    continue
            else:
                if roles and message["role"] not in roles:
                    continue
                if tool and not any(item["name"] == tool for item in message["tools"]):
                    continue
                if query and query not in searchable[id(message)]:
                    continue
            selected.append(message)
        bounded_limit = min(500, max(1, limit))
        # An offset past the end (a link from before a re-import) shows the last page, not nothing.
        bounded_offset = max(0, min(offset, max(0, len(selected) - 1)))
        page = selected[bounded_offset : bounded_offset + bounded_limit]
        repeats = self._derived(trajectory_id, run, "repeats", lambda: self._repeats(run))
        positions = {id(tool): index for index, tool in enumerate(run.tools)}
        base_agent = harness.base_agent(run)
        return {
            "total": len(selected),
            "offset": bounded_offset,
            "limit": bounded_limit,
            "items": [self._with_media_urls(trajectory_id, message, repeats, positions, base_agent) for message in page],
        }

    def _with_media_urls(
        self,
        trajectory_id: str,
        message: dict[str, Any],
        repeats: dict[str, dict[str, Any]] | None = None,
        positions: dict[int, int] | None = None,
        base_agent: str | None = None,
    ) -> dict[str, Any]:
        """Swap image payloads for URLs (inline base64 is served on demand, so a page of
        messages stays small) and annotate tools with their harness layer."""
        base = f"/api/trajectories/{trajectory_id}"

        def convert(images: list[dict[str, Any]], owner: str) -> list[dict[str, Any]]:
            converted = []
            for index, image in enumerate(images or []):
                if "path" in image:
                    converted.append({"url": f"{base}/media?path=" + _quote(image["path"])})
                elif "data" in image:
                    converted.append({"url": f"{base}/inline-image?ref={_quote(owner)}&i={index}", "media_type": image.get("media_type")})
                else:
                    converted.append(image)
            return converted

        copy = dict(message)
        copy["images"] = convert(message.get("images"), f"m:{message['step']}")
        tools = []
        for tool in message["tools"]:
            tool_copy = dict(tool)
            if tool.get("result"):
                # Calls are addressed by position: some exporters reuse call ids.
                owner = f"t:{positions[id(tool)]}" if positions and id(tool) in positions else f"t:{tool['id']}"
                tool_copy["result"] = {**tool["result"], "images": convert(tool["result"].get("images"), owner)}
            tool_copy["layer"] = signals.harness_layer(tool, base_agent)
            tool_copy["mutation"] = signals.is_mutation(tool)
            if repeats and tool["id"] in repeats:
                tool_copy["repeat_of"] = repeats[tool["id"]]
            tools.append(tool_copy)
        copy["tools"] = tools
        return copy

    def _derived(self, trajectory_id: str, run: NormalizedRun, name: str, build: Callable[[], Any]) -> Any:
        """A whole-run value needed by every page of messages (and every search keystroke),
        built once per parsed run instead of once per request."""
        with self._cache_lock:
            entry = self._derived_cache.get(trajectory_id)
            if entry is None or entry[0] is not run:
                entry = (run, {})
                self._derived_cache[trajectory_id] = entry
                while len(self._derived_cache) > CACHE_SIZE:
                    self._derived_cache.popitem(last=False)
            else:
                self._derived_cache.move_to_end(trajectory_id)
            values = entry[1]
        if name not in values:
            values[name] = build()
        return values[name]

    def _search_text(self, trajectory_id: str, run: NormalizedRun) -> dict[int, str]:
        """What the reader's search box looks in, per message: the text a person can see
        (reply, thinking, tool names, inputs, results), not field names or flags."""
        def build() -> dict[int, str]:
            out = {}
            for message in run.messages:
                parts = [message.get("text") or "", message.get("thinking") or ""]
                for tool in message.get("tools") or []:
                    tool_input = tool.get("input")
                    parts.append(tool.get("name") or "")
                    parts.append(tool_input if isinstance(tool_input, str) else json.dumps(tool_input, ensure_ascii=False, default=str))
                    parts.append((tool.get("result") or {}).get("text") or "")
                out[id(message)] = "\n".join(parts).casefold()
            return out

        return self._derived(trajectory_id, run, "search_text", build)

    @staticmethod
    def _repeats(run: NormalizedRun) -> dict[str, dict[str, Any]]:
        """For each call, the latest earlier call with the same tool and identical input."""
        last: dict[str, dict[str, Any]] = {}
        repeats: dict[str, dict[str, Any]] = {}
        for tool in run.tools:
            try:
                signature = tool["name"] + "\u0000" + json.dumps(tool.get("input"), sort_keys=True, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                continue
            if signature in last:
                repeats[tool["id"]] = last[signature]
            last[signature] = {"step": tool["step"], "id": tool["id"]}
        return repeats

    def inline_image(self, trajectory_id: str, ref: str, index: int) -> tuple[bytes, str]:
        """Bytes of a base64 image embedded in the transcript (by message step or call id)."""
        _, run = self._load(trajectory_id)
        kind, _, key = ref.partition(":")
        images: list[dict[str, Any]] = []
        if kind == "m":
            message = next((m for m in run.messages if str(m["step"]) == key), None)
            images = (message or {}).get("images") or []
        elif kind == "t":
            tool = run.tools[int(key)] if key.isdigit() and int(key) < len(run.tools) else next((t for t in run.tools if t["id"] == key), None)
            images = ((tool or {}).get("result") or {}).get("images") or []
        if not 0 <= index < len(images) or "data" not in images[index]:
            raise KeyError(ref)
        image = images[index]
        media_type = image.get("media_type")
        if media_type not in {"image/png", "image/jpeg", "image/gif", "image/webp"}:
            raise PermissionError("unsupported image type")
        data = image["data"]
        try:
            return base64.b64decode(data + "=" * (-len(data) % 4)), media_type
        except (ValueError, binascii.Error) as error:
            raise ValueError("image data is not valid base64") from error

    def resolve_media(self, trajectory_id: str, requested: str) -> Path:
        """Serve an image only if this trajectory's transcript references that exact path."""
        _, run = self._load(trajectory_id)
        candidate = Path(requested)
        if candidate.suffix.lower() not in IMAGE_SUFFIXES:
            raise PermissionError("Only image files can be served")
        referenced = {
            image.get("path")
            for message in run.messages
            for image in (message.get("images") or [])
        } | {
            image.get("path")
            for tool in run.tools
            for image in ((tool.get("result") or {}).get("images") or [])
        }
        if requested not in referenced:
            raise PermissionError("Image is not referenced by this trajectory")
        if not candidate.is_file():
            raise FileNotFoundError(requested)
        return candidate

    def resolve_file(self, trajectory_id: str, relative_path: str) -> Path:
        row = self.store.get_trajectory(trajectory_id)
        if row is None:
            raise KeyError(trajectory_id)
        root = Path(row["path"]).resolve()
        if not root.is_dir():
            raise FileNotFoundError(relative_path)
        candidate = (root / relative_path).resolve()
        if not candidate.is_relative_to(root):
            raise PermissionError("Requested file is outside the registered run")
        if not candidate.is_file():
            raise FileNotFoundError(candidate)
        return candidate

    # -- what the run built ---------------------------------------------------------------

    def _replayed(self, trajectory_id: str) -> tuple[dict[str, Any], NormalizedRun, artifact.Replay]:
        row, run = self._load(trajectory_id)
        return row, run, self._derived(trajectory_id, run, "replay", lambda: artifact.replay(run))

    def artifacts(self, trajectory_id: str) -> dict[str, Any]:
        """The files the run wrote, version by version (without their text), its design
        behaviours, and for a run with a v4 reward the step behind each failed check."""
        row, run, state = self._replayed(trajectory_id)
        files = artifact.history(state)
        deliverables = (run.task or {}).get("deliverables") or []
        root = Path(row["path"])
        for entry in files:
            if entry.get("deliverable") and root.is_dir():
                final = artifact.compare_with_disk(state.files[entry["path"]], root, deliverables)
                if final is not None:
                    entry["final"] = final
                    if final["matches"]:
                        # The last version is the kept file: nothing went unseen.
                        entry["uncertain_from_step"] = None
        main = artifact.main_file(state)
        reward = self.v4_reward_for(row)
        return {
            "files": files,
            "main": main["path"] if main else None,
            "deliverables": deliverables,
            "events": state.events,
            "behaviour": artifact.behaviour(state.events, len(run.messages)),
            "checks": artifact.link_checks(main, state.events, reward.get("failed") or []) if reward else [],
        }

    def artifact_text(self, trajectory_id: str, path: str, version: int) -> str:
        """The text of one replayed version of a file (version numbers start at 1)."""
        _, _, state = self._replayed(trajectory_id)
        entry = state.files.get(path)
        if entry is None or not 1 <= version <= len(entry["contents"]):
            raise KeyError(f"{path} v{version}")
        return entry["contents"][version - 1]

    def get_errors(self, trajectory_id: str) -> dict[str, Any]:
        _, run = self._load(trajectory_id)
        return error_aggregation(run)

    def get_artifact_diffs(self, trajectory_id: str) -> dict[str, Any]:
        row, run = self._load(trajectory_id)
        return artifact_diff(run, Path(row["path"]))

    def compare(self, trajectory_ids: list[str]) -> dict[str, Any]:
        return compare_runs([self._load(item)[1] for item in trajectory_ids])

    # -- reviews ------------------------------------------------------------------------

    def save_review(self, trajectory_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        row = self.store.get_trajectory(trajectory_id)
        if row is None:
            raise KeyError(trajectory_id)
        clean: dict[str, Any] = {}
        for key in ("predicted_status", "human_status"):
            if key in fields:
                value = fields[key]
                if value not in (None, "", *practice.HUMAN_STATUSES):
                    raise ValueError(f"{key} must be one of {practice.HUMAN_STATUSES}")
                clean[key] = value or None
        if "labels" in fields:
            labels = fields["labels"] or []
            if not isinstance(labels, list) or not all(isinstance(item, str) for item in labels):
                raise ValueError("labels must be a list of strings")
            clean["labels"] = sorted({item.strip() for item in labels if item.strip()})
        if "turning_step" in fields:
            value = fields["turning_step"]
            try:
                clean["turning_step"] = int(value) if value not in (None, "") else None
            except (TypeError, ValueError) as error:
                raise ValueError("turning_step must be an integer") from error
            if clean["turning_step"] is not None and not 1 <= clean["turning_step"] <= (row.get("steps") or 0):
                raise ValueError("turning_step is outside the trajectory")
        for key in ("turning_note", "hypothesis", "correction", "note"):
            if key in fields:
                clean[key] = (fields[key] or "").strip() or None
        if "intervention" in fields:
            if fields["intervention"] not in (None, "", *practice.INTERVENTIONS):
                raise ValueError("unknown intervention")
            clean["intervention"] = fields["intervention"] or None
        if "attribution" in fields:
            if fields["attribution"] not in (None, "", *practice.ATTRIBUTIONS):
                raise ValueError("unknown attribution")
            clean["attribution"] = fields["attribution"] or None
        if "blind" in fields:
            clean["blind"] = bool(fields["blind"])
        if "label_details" in fields:
            details = fields["label_details"] or {}
            if not isinstance(details, dict):
                raise ValueError("label_details must be an object")
            clean["label_details"] = {}
            for key, value in details.items():
                if not isinstance(value, dict):
                    raise ValueError("each label detail must be an object")
                severity = value.get("severity") or None
                if severity not in (None, *practice.SEVERITIES):
                    raise ValueError(f"severity must be one of {tuple(practice.SEVERITIES)}")
                entry = {k: v for k, v in (("severity", severity), ("decisive", bool(value.get("decisive")))) if v}
                if entry:
                    clean["label_details"][str(key)] = entry
        return self.store.save_review(trajectory_id, self.reviewer, clean)

    def delete_review(self, trajectory_id: str) -> None:
        self.store.delete_review(trajectory_id, self.reviewer)

    def suggest_review(self, trajectory_id: str, notes: dict[str, str]) -> dict[str, Any]:
        if self.store.get_trajectory(trajectory_id) is None:
            raise KeyError(trajectory_id)
        definitions = {key: definition for key, (_, _, definition) in practice.LABELS.items()}
        return self.analyzer.suggest_review(notes, definitions)

    # -- step annotations & excerpts ------------------------------------------------------

    def annotations(self, trajectory_id: str) -> list[dict[str, Any]]:
        if self.store.get_trajectory(trajectory_id) is None:
            raise KeyError(trajectory_id)
        return self.store.annotations(trajectory_id)

    def save_annotation(self, trajectory_id: str, fields: dict[str, Any], *, reviewer: str | None = None) -> dict[str, Any]:
        row = self.store.get_trajectory(trajectory_id)
        if row is None:
            raise KeyError(trajectory_id)
        note = str(fields.get("note") or "").strip()
        if not note:
            raise ValueError("note must not be empty")
        try:
            step = int(fields.get("step"))
        except (TypeError, ValueError) as error:
            raise ValueError("step must be an integer") from error
        if not 1 <= step <= (row.get("steps") or 0):
            raise ValueError("step is outside the trajectory")
        if reviewer is not None:
            author = reviewer.strip()
            if not author:
                raise ValueError("reviewer must not be empty")
        elif "agent" in fields and fields.get("agent") is not None:
            raw_agent = str(fields.get("agent") or "").strip()
            if raw_agent.startswith("agent:"):
                raw_agent = raw_agent[len("agent:"):].strip()
            if not raw_agent:
                raise ValueError("agent name must not be empty")
            author = f"agent:{raw_agent}"
        else:
            author = self.reviewer
        annotation_id = fields.get("id")
        if "label" in fields or not annotation_id:
            label = fields.get("label") or None
        else:
            # An edit that does not mention the label keeps it.
            label = next((item["label"] for item in self.store.annotations(trajectory_id) if item["id"] == int(annotation_id)), None)
        if label is not None and not isinstance(label, str):
            raise ValueError("label must be a string")
        return self.store.save_annotation(trajectory_id, author, step, note[:4000], label, int(annotation_id) if annotation_id else None)

    def delete_annotation(self, trajectory_id: str, annotation_id: int) -> None:
        self.store.delete_annotation(trajectory_id, self.reviewer, annotation_id)

    def trajectory_digest(
        self,
        trajectory_id: str,
        *,
        steps: str | None = None,
        max_chars: int = digest.DEFAULT_MAX_CHARS,
        fmt: str = "markdown",
    ) -> dict[str, Any] | str:
        """Read-only compact summary (and optional expanded step range) for one trajectory."""
        if fmt not in {"markdown", "json"}:
            raise ValueError("format must be 'markdown' or 'json'")
        row, run = self._load(trajectory_id)
        arts = self.artifacts(trajectory_id)
        reward = self.v4_reward_for(row)
        notes = self.store.annotations(trajectory_id)
        review = self.store.get_review(trajectory_id, self.reviewer)
        positions = {id(tool): index for index, tool in enumerate(run.tools)}
        base_agent = harness.base_agent(run)
        messages = [self._with_media_urls(trajectory_id, m, positions=positions, base_agent=base_agent) for m in run.messages]
        data = digest.build_trajectory_summary(
            row,
            run,
            reward=reward,
            artifacts_payload=arts,
            annotations=notes,
            review=review,
            messages=messages,
            steps_spec=steps,
            max_chars=max_chars,
        )
        return data if fmt == "json" else digest.render_trajectory_markdown(data)

    def collection_digest(
        self,
        collection: str,
        *,
        vs: str | None = None,
        shared_only: bool = False,
        top: int = 5,
        fmt: str = "markdown",
    ) -> dict[str, Any] | str:
        """Read-only collection overview (or side-by-side comparison), using indexed rows only."""
        if fmt not in {"markdown", "json"}:
            raise ValueError("format must be 'markdown' or 'json'")
        col = (collection or "").strip()
        if not col:
            raise ValueError("collection is required")
        episodes = self.store.episode_stats_rows([col])
        if not episodes:
            raise ValueError(f"unknown collection: {col}")
        st = self.stats(col)
        gr = self.groups(col, sort="spread")
        all_rewards = self.store.v4_rewards_all()
        matched = self.store.match_v4_rewards(episodes, all_rewards)
        v4_by_id = {tid: json.loads(rw["payload"]) for tid, rw in matched.items()}

        vs_col = (vs or "").strip() or None
        cmp = vs_gr = vs_eps = vs_v4_by_id = None
        if vs_col:
            cmp = self.stats_compare(col, vs_col, shared_only=shared_only)
            vs_gr = self.groups(vs_col, sort="spread")
            vs_eps = self.store.episode_stats_rows([vs_col])
            vs_matched = self.store.match_v4_rewards(vs_eps, all_rewards)
            vs_v4_by_id = {tid: json.loads(rw["payload"]) for tid, rw in vs_matched.items()}

        data = digest.build_collection_digest(
            col,
            stats=st,
            groups=gr,
            episodes=episodes,
            v4_by_id=v4_by_id,
            vs_collection=vs_col,
            compare=cmp,
            vs_groups=vs_gr,
            vs_episodes=vs_eps,
            vs_v4_by_id=vs_v4_by_id,
            top=top,
        )
        return data if fmt == "json" else digest.render_collection_digest_markdown(data)

    def excerpt(self, trajectory_id: str, steps: str | None, hide_outcome: bool = False) -> str:
        """Markdown of the chosen steps (default: annotated steps and the turning point)."""
        row, run = self._load(trajectory_id)
        notes = self.store.annotations(trajectory_id)
        review = self.store.get_review(trajectory_id, self.reviewer)
        if steps and steps.strip():
            chosen = excerpt.parse_steps(steps, len(run.messages))
        else:
            chosen = sorted({item["step"] for item in notes} | ({review["turning_step"]} if review and review.get("turning_step") else set()))
        if not chosen:
            raise ValueError("no steps: annotate some steps or give a range such as 3-9, 15")
        return excerpt.markdown_excerpt(run, row, chosen, notes, review, hide_outcome=hide_outcome)

    def export_jev(self, collection: str, out: Path, url_base: str = "") -> dict[str, Any]:
        """One JSONL line per trajectory of a collection: where it is in its source file,
        its Jev step scan, task check and summary, and the step index and timeline the
        reader uses (the layout of the rewrite project's jev.random20.jsonl)."""
        rows = sorted(
            self.store.all_trajectories(collection),
            key=lambda row: (row["path"], int((row.get("locator") or {}).get("row", 0))),
        )
        if not rows:
            raise ValueError(f"no trajectories in collection {collection!r}")
        out = out.expanduser()
        if out.exists():
            raise ValueError(f"{out} already exists")
        out.parent.mkdir(parents=True, exist_ok=True)
        written = missing = 0
        with out.open("w", encoding="utf-8") as handle:
            for row in rows:
                trajectory = self.get_trajectory(row["id"], timeline=True)
                jev = self._cached_jev(row["id"], row)
                missing += jev is None or jev.get("steps") is None
                position = int((row.get("locator") or {}).get("row", 0))
                record = {
                    "sample_id": row.get("run_id"),
                    "trajectory_id": row["id"],
                    "source_path": row["path"],
                    "source_row_0based": position,
                    "source_line_1based": position + 1,
                    "trajectory_url": f"{url_base.rstrip('/')}/#/t/{row['id']}" if url_base else None,
                    "jev": jev,
                    "step_index": trajectory["step_index"],
                    "timeline": trajectory.get("timeline"),
                }
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                written += 1
        return {"path": str(out), "written": written, "without_jev": missing, "jev_version": STEP_VERSION}

    def export_reviews(self, collection: str | None = None) -> str:
        lines = []
        for review in self.store.reviews(collection):
            lines.append(json.dumps(review, ensure_ascii=False))
        return "\n".join(lines) + ("\n" if lines else "")

    # -- practice & stats ---------------------------------------------------------------

    def queue(self, collection: str | None, date: str | None, size: int) -> dict[str, Any]:
        day = date or datetime.now(UTC).date().isoformat()
        rows, head_of = self._episodes(collection)
        # An episode with a v4 reward is judged by the reward, not by the harness verifier;
        # keep `raw_outcome_status` so underlying trial errors can still be bucketed.
        all_rewards = self.store.v4_rewards_all()
        matched_raw = self.store.match_v4_rewards(rows, all_rewards)
        enriched: list[dict[str, Any]] = []
        for row in rows:
            item = {**row, "raw_outcome_status": row.get("outcome_status")}
            rw_row = matched_raw.get(row["id"])
            if rw_row is not None:
                payload = json.loads(rw_row["payload"])
                masked = v4_reward.is_masked(payload)
                st = v4_reward.status(payload)
                item.update(
                    outcome_status=st,
                    v4_label=rw_row["label"],
                    v4_tier=payload.get("tier"),
                    v4_tier_name=payload.get("tier_name"),
                    v4_r=None if masked else payload.get("R"),
                    v4_masked=masked,
                    v4_status=st,
                    v4_scorer=payload.get("scorer"),
                    v4_is_top=v4_reward.is_top_tier(payload),
                    v4_masked_reason=v4_reward.masked_reason(payload) if masked else None,
                )
            enriched.append(item)
        reviews = self._episode_reviews(collection, head_of)
        queue = practice.build_queue(
            enriched, reviews, date=day, seed_scope=f"{collection or '*'}:{self.reviewer}", size=max(4, min(100, size))
        )
        for item in queue["items"]:
            item["trajectory"] = self._list_item(item["trajectory"])
        return queue

    def _episode_reviews(self, collection: str | None, head_of: dict[str, str]) -> dict[str, dict[str, Any]]:
        """This reviewer's latest review of each episode, by the episode head's id: an
        episode read on two of its segments is one read episode, not two."""
        reviews: dict[str, dict[str, Any]] = {}
        for review in self.store.reviews(collection, self.reviewer):
            head = head_of.get(review["trajectory_id"], review["trajectory_id"])
            if head not in reviews or review["updated_at"] > reviews[head]["updated_at"]:
                reviews[head] = review
        return reviews

    def stats(self, collection: str | None) -> dict[str, Any]:
        raw_episodes = self.store.episode_stats_rows([collection] if collection else None)
        head_of = self.store.episode_head_map(collection)
        all_rewards = self.store.v4_rewards_all()
        matched_raw = self.store.match_v4_rewards(raw_episodes, all_rewards)
        v4_by_id = {tid: json.loads(rw["payload"]) for tid, rw in matched_raw.items()}
        decks = [{"id": tid, "reward": rw} for tid, rw in v4_by_id.items()]
        # An episode with a v4 reward is judged by the reward, not by the harness verifier.
        judged = {tid: v4_reward.status(rw) for tid, rw in v4_by_id.items()}
        episodes = []
        for row in raw_episodes:
            summary = row.get("episode") or {}
            merged = row
            if summary:
                merged = {
                    **row,
                    "steps": summary.get("steps", row.get("steps")),
                    "tool_errors": summary.get("tool_errors", row.get("tool_errors")),
                    "flags": summary.get("flags", row.get("flags")),
                }
            if row["id"] in judged:
                merged = {**merged, "outcome_status": judged[row["id"]]}
            episodes.append(merged)
        reviews = [
            {**review, "outcome_status": judged[head]} if head in judged else review
            for head, review in self._episode_reviews(collection, head_of).items()
        ]
        result = practice.collection_stats(episodes, reviews, jev_version=STEP_VERSION)
        result["tasks"] = len({row["task_key"] for row in raw_episodes if row.get("task_key")})
        result["v4"] = v4_reward.collection_stats(decks)
        result["behaviour"] = practice.behaviour_stats(raw_episodes, v4_by_id)
        result["readiness"] = readiness_stats(self.store.all_trajectories(collection, columns=("id", "readiness")))
        result["harness"] = harness_stats(self.store.all_trajectories(collection, columns=("id", "signals", "jev_summary")))
        result["jev"]["usage"] = self.store.jev_usage(collection)
        return result

    def stats_compare(self, collection_a: str | None, collection_b: str, *, shared_only: bool = False) -> dict[str, Any]:
        """Side-by-side collection statistics (behaviour, length, errors, v4 rewards and check
        deltas), with task overlap count and optional restriction to shared tasks."""
        col_a = (collection_a or "").strip() or None
        col_b = (collection_b or "").strip()
        if not col_b:
            raise ValueError("collection b is required")
        if col_a == col_b:
            raise ValueError("cannot compare a collection with itself")
        rows_a = self.store.episode_stats_rows([col_a] if col_a else None)
        rows_b = self.store.episode_stats_rows([col_b])
        if col_a and not rows_a:
            raise ValueError(f"unknown collection: {col_a}")
        if not rows_b:
            raise ValueError(f"unknown collection: {col_b}")
        tasks_a = {r["task_key"] for r in rows_a if r.get("task_key")}
        tasks_b = {r["task_key"] for r in rows_b if r.get("task_key")}
        shared = tasks_a & tasks_b
        overlap = {
            "tasks_a": len(tasks_a),
            "tasks_b": len(tasks_b),
            "shared_tasks": len(shared),
            "episodes_a": len(rows_a),
            "episodes_b": len(rows_b),
            "shared_episodes_a": sum(1 for r in rows_a if r.get("task_key") in shared),
            "shared_episodes_b": sum(1 for r in rows_b if r.get("task_key") in shared),
        }
        if shared_only:
            rows_a = [r for r in rows_a if r.get("task_key") in shared]
            rows_b = [r for r in rows_b if r.get("task_key") in shared]
        all_rewards = self.store.v4_rewards_all()

        def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
            matched = self.store.match_v4_rewards(rows, all_rewards)
            v4_by_id = {tid: json.loads(rw["payload"]) for tid, rw in matched.items()}
            decks = [{"id": tid, "reward": rw} for tid, rw in v4_by_id.items()]
            judged = {tid: v4_reward.status(rw) for tid, rw in v4_by_id.items()}
            outcomes: dict[str, int] = {}
            for row in rows:
                st = judged.get(row["id"], row.get("outcome_status") or "unknown")
                outcomes[st] = outcomes.get(st, 0) + 1
            return {
                "total": len(rows),
                "tasks": len({r["task_key"] for r in rows if r.get("task_key")}),
                "outcomes": outcomes,
                "v4": v4_reward.collection_stats(decks),
                "behaviour": practice.behaviour_stats(rows, v4_by_id),
            }

        side_a = summarize(rows_a)
        side_b = summarize(rows_b)
        return {
            "a": col_a,
            "b": col_b,
            "shared_only": bool(shared_only),
            "overlap": overlap,
            "stats_a": side_a,
            "stats_b": side_b,
            "check_deltas": practice.check_deltas(side_a["v4"], side_b["v4"]),
        }

    def _detect_rl_runs(
        self,
        all_rewards: list[dict[str, Any]],
        col_order: dict[str, str],
    ) -> tuple[list[dict[str, Any]], dict[str, int]]:
        """Auto-detect RL runs from `v4_rewards` rows that carry `rl_step` and share an
        episodes parent directory. Returns `(detected_runs, step_by_collection)`."""
        rl_rewards = []
        parsed_step: dict[int, int] = {}
        for idx, rw in enumerate(all_rewards):
            raw = rw.get("payload") or ""
            if '"rl_step"' not in raw:
                continue
            try:
                payload = json.loads(raw)
            except ValueError:
                continue
            step = payload.get("rl_step")
            if isinstance(step, int) and not isinstance(step, bool):
                rl_rewards.append(rw)
                parsed_step[id(rw)] = step
        if not rl_rewards:
            return [], {}
        heads = self.store.episode_head_paths()
        matched = self.store.match_v4_rewards(heads, rl_rewards)
        head_col = {row["id"]: row["collection"] for row in heads}
        by_col_steps: dict[str, set[int]] = {}
        by_col_parents: dict[str, dict[str, int]] = {}
        for tid, rw in matched.items():
            col = head_col.get(tid)
            if not col:
                continue
            by_col_steps.setdefault(col, set()).add(parsed_step[id(rw)])
            parent = str(Path(rw["runs_root"]).parent)
            counts = by_col_parents.setdefault(col, {})
            counts[parent] = counts.get(parent, 0) + 1
        step_by_col: dict[str, int] = {}
        runs_by_parent: dict[str, list[dict[str, Any]]] = {}
        for col, steps in by_col_steps.items():
            step = min(steps)
            step_by_col[col] = step
            parent = max(by_col_parents[col].items(), key=lambda pair: pair[1])[0]
            runs_by_parent.setdefault(parent, []).append({"collection": col, "rl_step": step})
        detected = []
        for parent, entries in runs_by_parent.items():
            entries.sort(key=lambda item: (item["rl_step"], item["collection"]))
            p = Path(parent)
            run_root = str(p.parent) if p.name == "episodes" else parent
            latest = max((col_order.get(item["collection"], "") for item in entries), default="")
            detected.append({
                "run_root": run_root,
                "name": Path(run_root).name or run_root,
                "collections": entries,
                "_latest": latest,
            })
        detected.sort(key=lambda item: (-len(item["collections"]), item["_latest"]), reverse=False)
        # Prefer the run with the most steps; break ties by most recently imported.
        detected.sort(key=lambda item: (len(item["collections"]), item["_latest"]), reverse=True)
        for item in detected:
            item.pop("_latest", None)
        return detected, step_by_col

    def run_stats(self, collections: list[str] | None = None) -> dict[str, Any]:
        """Ordered multi-collection training run / checkpoint progression view.

        Without `collections`, auto-detects RL runs via `rl_step` and shared episodes parent
        directory and selects the primary detected run in step order; otherwise honors the
        caller's exact collection order (useful for fixed-eval checkpoints too)."""
        col_rows = self.store.collections(self.reviewer)
        all_names = [row["collection"] for row in col_rows]
        col_imported = {row["collection"]: row.get("imported_at") or "" for row in col_rows}
        known = set(all_names)
        all_rewards = self.store.v4_rewards_all()
        detected_runs, step_by_col = self._detect_rl_runs(all_rewards, col_imported)

        given = collections is not None
        if given:
            selected = list(dict.fromkeys(name for name in (collections or []) if name))
            unknown = [name for name in selected if name not in known]
            if unknown:
                raise ValueError("unknown collection: " + ", ".join(unknown))
            rule = "given"
        elif detected_runs:
            selected = [item["collection"] for item in detected_runs[0]["collections"]]
            rule = "auto_rl"
        else:
            shared = self.store.collections_sharing_tasks()
            selected = list(reversed(shared)) if shared else list(reversed(all_names))
            rule = "fallback"

        rows_all = self.store.episode_stats_rows(selected) if selected else []
        by_col: dict[str, list[dict[str, Any]]] = {name: [] for name in selected}
        for row in rows_all:
            by_col[row["collection"]].append(row)
        matched_all = self.store.match_v4_rewards(rows_all, all_rewards)
        payload_cache: dict[str, dict[str, Any]] = {
            tid: json.loads(rw["payload"]) for tid, rw in matched_all.items()
        }

        steps_out: list[dict[str, Any]] = []
        task_sets: list[set[str]] = []
        check_meta: dict[str, dict[str, Any]] = {}
        for name in selected:
            col_eps = by_col[name]
            col_v4_by_id = {r["id"]: payload_cache[r["id"]] for r in col_eps if r["id"] in payload_cache}
            decks = [{"id": tid, "reward": rw} for tid, rw in col_v4_by_id.items()]
            v4 = v4_reward.collection_stats(decks)
            beh = practice.behaviour_stats(col_eps, col_v4_by_id)
            tasks = {r["task_key"] for r in col_eps if r.get("task_key")}
            task_sets.append(tasks)

            v4_summary = None
            checks_map: dict[str, dict[str, Any]] = {}
            if v4:
                tier_counts = {str(t): 0 for t in range(5)}
                tier_counts["masked"] = v4["masked"]
                for entry in v4["tiers"]:
                    if entry["tier"] == "masked":
                        tier_counts["masked"] = entry["count"]
                    elif isinstance(entry["tier"], int) and 0 <= entry["tier"] <= 4:
                        tier_counts[str(entry["tier"])] += entry["count"]
                scored = v4["scored"]
                top_tier = v4["statuses"]["pass"]
                top_share = round(top_tier / scored, 4) if scored else None
                v4_summary = {
                    "decks": v4["decks"],
                    "scored": scored,
                    "masked": v4["masked"],
                    "r_mean": v4["r_mean"],
                    "r_median": v4["r_median"],
                    "tiers": tier_counts,
                    "max_tier": v4.get("max_tier", v4_reward.DEFAULT_TOP_TIER),
                    "top_tier": top_tier,
                    "top_tier_share": top_share,
                    "tier4": top_tier,
                    "tier4_share": top_share,
                    "masked_share": round(v4["masked"] / v4["decks"], 4) if v4["decks"] else None,
                    "clean": v4["clean"],
                    "clean_share": round(v4["clean"] / v4["decks"], 4) if v4["decks"] else None,
                    "masked_reasons": v4["masked_reasons"],
                    "scorer_events": v4["scorer_events"],
                    "subscores": v4["subscores"],
                }
                for chk in v4["checks"]:
                    cid = chk["id"]
                    sevs = chk.get("severities") or {}
                    sev = max(sevs.items(), key=lambda pair: pair[1])[0] if sevs else None
                    checks_map[cid] = {
                        "decks": chk["decks"],
                        "total": v4["decks"],
                        "share": round(chk["decks"] / v4["decks"], 4) if v4["decks"] else None,
                    }
                    check_meta.setdefault(cid, {"id": cid, "layer": chk.get("layer"), "severity": sev})

            all_metrics = beh["length"]["all"]["metrics"]
            steps_out.append({
                "collection": name,
                "rl_step": step_by_col.get(name),
                "episodes": len(col_eps),
                "tasks": len(tasks),
                "sandbox_slides": beh["sandbox_slides"],
                "v4": v4_summary,
                "group_signal": beh["group_signal"],
                "trial_failures": beh["errors"],
                "medians": {k: all_metrics[k]["p50"] for k in practice.LENGTH_METRICS},
                "signals": {
                    s["key"]: {"hits": s["hits"], "applicable": s["applicable"], "share": s["share"]}
                    for s in beh["signals"]
                },
                "cross_items": {
                    c["key"]: {"hits": c["hits"], "applicable": c["applicable"], "share": c["share"]}
                    for c in beh["cross_items"]
                },
                "design": beh["design"],
                "checks": checks_map,
            })

        # Rank v4 checks by failure-rate change across steps (first -> last, then max swing, then max share).
        top_checks = []
        for cid, meta in check_meta.items():
            series = []
            for step in steps_out:
                if step["v4"] is None:
                    series.append(None)
                else:
                    entry = step["checks"].get(cid)
                    series.append(entry["share"] if entry else 0.0)
            valid = [v for v in series if v is not None]
            if not valid:
                continue
            first_share = valid[0]
            last_share = valid[-1]
            delta = round(last_share - first_share, 4) if len(valid) >= 2 else None
            swing = round(max(valid) - min(valid), 4) if len(valid) >= 2 else 0.0
            top_checks.append({
                **meta,
                "first_share": first_share,
                "last_share": last_share,
                "delta": delta,
                "max_swing": swing,
                "max_share": max(valid),
            })
        top_checks.sort(
            key=lambda item: (
                -(abs(item["delta"]) if item["delta"] is not None else -1.0),
                -item["max_swing"],
                -item["max_share"],
                item["id"],
            )
        )
        top_checks = top_checks[:12]

        adjacent = []
        for i in range(len(steps_out) - 1):
            ta, tb_set = task_sets[i], task_sets[i + 1]
            adjacent.append({
                "a": steps_out[i]["collection"],
                "b": steps_out[i + 1]["collection"],
                "tasks_a": len(ta),
                "tasks_b": len(tb_set),
                "shared": len(ta & tb_set),
            })
        overlap_summary = {
            "adjacent": adjacent,
            "all_disjoint": bool(adjacent) and all(pair["shared"] == 0 for pair in adjacent),
            "all_same_tasks": bool(adjacent) and all(
                pair["tasks_a"] > 0 and pair["shared"] == pair["tasks_a"] == pair["tasks_b"] for pair in adjacent
            ),
        }

        return {
            "rule": rule,
            "detected_runs": detected_runs,
            "all_collections": all_names,
            "steps": steps_out,
            "top_checks": top_checks,
            "overlap_summary": overlap_summary,
        }

    def groups(self, collection: str | None = None, *, sort: str = "spread", zero_signal_only: bool = False) -> dict[str, Any]:
        """Per-task rollout groups with R distribution, zero-signal flags and best/worst pair links."""
        col = (collection or "").strip() or None
        raw_episodes = self.store.episode_stats_rows([col] if col else None)
        all_rewards = self.store.v4_rewards_all()
        matched_raw = self.store.match_v4_rewards(raw_episodes, all_rewards)
        v4_by_id = {tid: json.loads(rw["payload"]) for tid, rw in matched_raw.items()}
        result = practice.task_groups(raw_episodes, v4_by_id, sort=sort, zero_signal_only=zero_signal_only)
        result["collection"] = col
        result["sort"] = sort
        result["zero_signal_only"] = bool(zero_signal_only)
        return result

    def taxonomy(self) -> dict[str, Any]:
        return {**practice.taxonomy(), "readiness_issues": readiness.ISSUE_LABELS, "jev_flags": STEP_FLAG_LABELS,
                "jev_thresholds": {key: flag_threshold(key) for key in (*STEP_NOULS, HARNESS_FLAG)}, "jev_unvalidated": list(UNVALIDATED),
                "rewrite_errors": rewrite_review.ERROR_TYPES, "rewrite_misses": rewrite_review.MISS_TYPES,
                "failure_kinds": FAILURE_KIND_LABELS}

    # -- Jev ----------------------------------------------------------------------------

    def _cached_jev(self, trajectory_id: str, row: dict[str, Any]) -> dict[str, Any] | None:
        steps = self.store.get_jev(trajectory_id, "steps", STEP_VERSION, row.get("fingerprint"))
        task = self.store.get_jev(trajectory_id, "task", TASK_VERSION, row.get("fingerprint"))
        if steps is None and task is None:
            return None
        return {"steps": steps, "task": task, "summary": row.get("jev_summary")}

    def _paid_lock(self, trajectory_id: str, kind: str) -> threading.Lock:
        """One lock per trajectory and kind of paid Jev work: two requests for the same scan
        (a second click, the reader opened twice, a batch and a reader) run one after the
        other, and the second finds the first one's cached result."""
        with self._cache_lock:
            return self._paid_locks.setdefault((trajectory_id, kind), threading.Lock())

    def analyze(self, trajectory_id: str, force: bool = False) -> dict[str, Any]:
        row, run = self._load(trajectory_id)
        fingerprint = row.get("fingerprint")
        with self._paid_lock(trajectory_id, "analyze"):
            steps = None if force else self.store.get_jev(trajectory_id, "steps", STEP_VERSION, fingerprint)
            task = None if force else self.store.get_jev(trajectory_id, "task", TASK_VERSION, fingerprint)
            try:
                if steps is None:
                    steps = self.analyzer.analyze_steps(run)
                    # A scan in which every request failed (Jev down) is not kept, so the next
                    # open or batch retries it, and it is an error: the task check is not paid
                    # for and a batch counts the failure. A partly failed one is kept and shown
                    # with its failed-step count: a step that always fails must not re-bill the
                    # whole scan on every open.
                    if not _scan_usable(steps):
                        raise ValueError(f"Jev step scan failed: all {steps.get('errors')} requests failed")
                    self.store.put_jev(trajectory_id, "steps", STEP_VERSION, fingerprint, steps.get("model"), steps.get("input_tokens"), steps)
                if task is None:
                    task = self.analyzer.analyze_task(run)
                    self.store.put_jev(trajectory_id, "task", TASK_VERSION, fingerprint, task.get("model"), task.get("input_tokens"), task)
            except JevUnavailable as error:
                raise ValueError(f"Jev unavailable: {error}") from error
            summary = dict(steps.get("summary") or {})
            summary["final_claim"] = (task.get("final_claim") or {}).get("choice")
            summary["task_ambiguity"] = (task.get("task_ambiguity") or {}).get("score")
            summary["consistency"] = outcome_consistency(task.get("final_claim"), run.outcome)
            summary["version"] = STEP_VERSION
            self.store.set_jev_summary(trajectory_id, summary)
            return {"steps": steps, "task": task, "summary": summary}

    def batch_rows(self, collection: str | None, limit: int, include_done: bool = False) -> list[dict[str, Any]]:
        """Trajectories a Jev batch would analyze: never analyzed, or by an older version."""
        return [
            row for row in self.store.all_trajectories(collection)
            if include_done or not row.get("jev_summary") or row["jev_summary"].get("version") != STEP_VERSION
        ][: max(1, limit)]

    def run_batch(self, rows: list[dict[str, Any]], progress: Callable[..., None] | None = None) -> dict[str, Any]:
        """Analyze rows one by one; stop after BATCH_STOP_AFTER failures in a row.

        A failure after the Jev call (e.g. the result cannot be stored) still costs the
        requests, so a run of failures means something is broken: stop rather than keep
        paying for results that are thrown away.
        """
        failed: list[dict[str, Any]] = []
        tokens = processed = streak = 0
        stopped = None
        for row in rows:
            processed += 1
            try:
                result = self.analyze(row["id"])
                tokens += (result["steps"] or {}).get("input_tokens") or 0
                streak = 0
            except Exception as error:
                failed.append({"id": row["id"], "error": str(error)[:200]})
                streak += 1
                if streak >= BATCH_STOP_AFTER:
                    stopped = f"stopped after {streak} failures in a row: {str(error)[:200]}"
            if progress:
                progress(done=processed, message=f"{row['title'][:60]}")
            if stopped:
                break
        return {
            "analyzed": processed - len(failed),
            "failed": failed,
            "input_tokens": tokens,
            "not_run": len(rows) - processed,
            "stopped": stopped,
        }

    def start_batch_analysis(self, collection: str | None, limit: int, include_done: bool = False) -> dict[str, Any]:
        rows = self.batch_rows(collection, limit, include_done)

        def work(progress: Callable[..., None]) -> dict[str, Any]:
            progress(done=0, total=len(rows))
            return self.run_batch(rows, progress)

        return self.jobs.start("jev", work, scope=collection or "", exclusive=True)

    def ledgers(self, trajectory_id: str, *, run_jev: bool = False, force: bool = False) -> dict[str, Any]:
        """Requirement / delegation / plan / hook / compaction ledgers.

        Without `run_jev` this returns the cached Jev version when there is one, otherwise
        the code-only ledgers (cheap, computed on the fly).
        """
        row, run = self._load(trajectory_id)
        fingerprint = row.get("fingerprint")
        instruction = (run.task or {}).get("instruction") or row.get("instruction")
        with self._paid_lock(trajectory_id, "ledgers") if run_jev else contextlib.nullcontext():
            cached = None if force else self.store.get_jev(trajectory_id, "ledgers", LEDGER_VERSION, fingerprint)
            if cached is not None:
                return cached
            if not run_jev:
                return build_ledgers(run, instruction, None)
            if not self.analyzer.available():
                raise ValueError("Jev unavailable: TYPESAFE_API_KEY is not set")
            result = build_ledgers(run, instruction, self.analyzer)
            if result.get("error"):
                raise ValueError(result["error"])
            if not result.get("incomplete"):
                self.store.put_jev(trajectory_id, "ledgers", LEDGER_VERSION, fingerprint, None, result.get("input_tokens"), result)
            return result

    def find_steps(self, trajectory_id: str, query: str) -> dict[str, Any]:
        if not query.strip():
            raise ValueError("query must not be empty")
        _, run = self._load(trajectory_id)
        try:
            return self.analyzer.find_steps(run, query.strip())
        except JevUnavailable as error:
            raise ValueError(f"Jev unavailable: {error}") from error

    # -- loading ------------------------------------------------------------------------

    def _load(self, trajectory_id: str, *, cache: bool = True) -> tuple[dict[str, Any], NormalizedRun]:
        """The index row and the parsed transcript. `cache=False` (bulk reads such as
        search snippets) leaves the reader's small LRU cache alone."""
        row = self.store.get_trajectory(trajectory_id)
        if row is None:
            raise KeyError(trajectory_id)
        path = Path(row["path"])
        if not path.exists():
            raise FileNotFoundError(str(path))
        adapter = adapter_registry.get_adapter(row["adapter_id"])
        stamp = adapter_registry.fingerprint(adapter, path)
        with self._cache_lock:
            cached = self._cache.get(trajectory_id)
            if cached is not None and cached[0] == stamp:
                self._cache.move_to_end(trajectory_id)
                return row, cached[1]
        run = adapter.load(path, row.get("locator"))
        if row.get("run_id") and run.run_id and run.run_id != row["run_id"]:
            # A multi-sample file rewritten in place: the stored offset now points at another
            # sample. Showing it would attach notes, reviews and paid scans to the wrong run.
            raise ValueError(
                f"source changed since import (expected sample {row['run_id']}, found {run.run_id}); re-index the collection"
            )
        if not cache:
            return row, run
        with self._cache_lock:
            self._cache[trajectory_id] = (stamp, run)
            while len(self._cache) > CACHE_SIZE:
                self._cache.popitem(last=False)
        return row, run


def _summarize_record(record: dict[str, Any], clip: int = 600) -> dict[str, Any]:
    """What the batch overview and change queue need from a record page payload."""
    rows = record.get("rows") or []
    changes = []
    for change in record.get("changes") or []:
        row = rows[change["row"]]
        step = (row.get("after") or {}).get("step") or next((ref["step"] for ref in row.get("before") or []), None)
        entry: dict[str, Any] = {
            "id": change["id"], "kind": change["kind"], "field": change.get("field"), "step": step, "row_kind": row.get("kind"),
            "explained": change.get("explained"),
            "annotations": [
                {key: (value[:clip] if isinstance(value, str) else value) for key, value in edit.items() if key in {"category", "source", "reason", "refs", "warnings", "target", "key"}}
                for edit in change.get("annotations") or []
            ],
        }
        if change["kind"] == "text":
            entry.update(removed=(change.get("removed") or "")[:clip], added=(change.get("added") or "")[:clip])
        elif change["kind"] == "tool":
            tool = next((item for item in row.get("tools") or [] if item.get("change_id") == change["id"]), {})
            entry.update(tool=tool.get("name"), change=tool.get("change"), removed=(tool.get("input") or "")[:clip] if tool.get("change") == "removed" and isinstance(tool.get("input"), str) else "")
        else:
            entry.update(change=change.get("change"))
        changes.append(entry)
    return {
        "status": record.get("status"),
        "missing": record.get("rewritten") is None,
        "original_missing": record.get("original") is None,
        "steps": [(record.get("original") or {}).get("steps"), (record.get("rewritten") or {}).get("steps")],
        "aligned_by": record.get("aligned_by"),
        "changes": changes,
        "residue": [{"key": item["key"], "kind": item["kind"], "name": item["name"], "steps": item["steps"]} for item in record.get("residue") or []],
        "syncs": [{"direction": sync.get("direction"), "ok": sync.get("ok")} for sync in record.get("syncs") or []],
    }


def step_tokens(message: dict[str, Any]) -> dict[str, int]:
    """Estimated tokens of one step, split into trained (the model's own turn: text,
    reasoning, tool calls) and context (everything else, tool results included)."""
    own = estimate_tokens(message.get("text") or "") + estimate_tokens(message.get("thinking") or "")
    calls = sum(estimate_tokens(tool["input"] if isinstance(tool.get("input"), str) else json.dumps(tool.get("input"), ensure_ascii=False, default=str)) for tool in message["tools"])
    results = sum(estimate_tokens((tool.get("result") or {}).get("text") or "") for tool in message["tools"])
    if message["role"] in readiness.TRAINED_ROLES:
        return {"trained": own + calls, "context": results}
    return {"trained": 0, "context": own + calls + results}


def harness_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Per trajectory (training sample): which harness components its trained turns use,
    and how many Jev judged to depend on the harness."""
    traced = [(row.get("signals") or {}).get("values", {}).get("harness") for row in rows]
    traced = [trace for trace in traced if trace]
    components: dict[tuple[str, str], dict[str, Any]] = {}
    for trace in traced:
        for item in trace["components"]:
            entry = components.setdefault((item["kind"], item["name"]), {"kind": item["kind"], "name": item["name"], "present": 0, **{how: 0 for how in harness.USES}, "any": 0, "agent_output": 0})
            entry["present"] += 1
            entry["agent_output"] += bool(item.get("agent_output"))
            for how in harness.USES:
                entry[how] += bool(item.get(how))
            entry["any"] += any(item.get(how) for how in harness.USES)
    analyzed = [row["jev_summary"] for row in rows if isinstance(row.get("jev_summary"), dict) and row["jev_summary"].get("version") == STEP_VERSION]
    kinds: dict[str, int] = {}
    for summary in analyzed:
        for kind, count in (summary.get("harness_counts") or {}).items():
            kind = "unclear" if kind == "none" else kind  # summaries written before the fix
            kinds[kind] = kinds.get(kind, 0) + bool(count)
    return {
        "trajectories": len(rows),
        "traced": len(traced),
        "with_components": sum(1 for trace in traced if trace["components"]),
        "rule_hits": sum(1 for trace in traced if trace.get("steps")),
        "jev_analyzed": len(analyzed),
        "jev_hits": sum(1 for summary in analyzed if (summary.get("flag_counts") or {}).get("harness_reliance")),
        "jev_kinds": kinds,
        "components": sorted(components.values(), key=lambda item: (-item["any"], -item["present"]))[:60],
    }


def readiness_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Training readiness over every trajectory (each one is a training sample)."""
    checked = [row["readiness"] for row in rows if isinstance(row.get("readiness"), dict)]
    issues: dict[str, dict[str, int]] = {}
    for item in checked:
        for issue in item.get("issues", []):
            entry = issues.setdefault(issue["key"], {"count": 0, "block": 0})
            entry["count"] += 1
            entry["block"] += issue["severity"] == "block"
    tokens = sorted(item.get("tokens") or 0 for item in checked)

    def quantile(q: float) -> int | None:
        return tokens[min(len(tokens) - 1, int(q * (len(tokens) - 1)))] if tokens else None

    shares = [item.get("trained_share") or 0 for item in checked]
    return {
        "checked": len(checked),
        "ready": sum(1 for item in checked if item.get("ready")),
        "issues": [
            {"key": key, "label": readiness.ISSUE_LABELS.get(key, key), **value}
            for key, value in sorted(issues.items(), key=lambda pair: -pair[1]["count"])
        ],
        "tokens": {"p50": quantile(0.5), "p90": quantile(0.9), "max": tokens[-1] if tokens else None, "total": sum(tokens)},
        "trained_share": round(sum(shares) / len(shares), 3) if shares else None,
        "max_seq_len": readiness.MAX_SEQ_LEN,
    }


def inherit_group_titles(rows: list[dict[str, Any]]) -> None:
    """Context segments after compaction have no task message of their own; give them
    the title, task and instruction of the first segment in the same group."""
    heads: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.get("group_key") and row.get("instruction") and row.get("group_role") != "subagent":
            heads.setdefault(row["group_key"], row)
    for row in rows:
        head = heads.get(row.get("group_key") or "")
        if head is None or head is row or row.get("instruction"):
            continue
        suffix = f" · 分段 {row['segment']}" if row.get("segment") else ""
        row["title"] = (head["title"] or "") + suffix
        row["instruction"] = head["instruction"]
        row["task_key"] = row.get("task_key") or head.get("task_key")


def _quote(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe="")
