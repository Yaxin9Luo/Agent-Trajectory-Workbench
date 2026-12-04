"""SQLite index of imported trajectories, human reviews and cached Jev results.

Source files are never copied: a trajectory row stores the source path, the adapter and
a locator (e.g. a byte offset into a multi-GB JSONL file), plus the summary and signals
computed at import so lists, queues and statistics never reparse transcripts.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable

from trajectory_workbench import v4_reward


def _sql_v4_is_top_tier(masked: Any, r_value: Any, tier: Any, tier_name: Any, scorer: Any) -> int:
    return int(
        v4_reward.is_top_tier(
            {"masked": bool(masked), "R": r_value, "tier": tier, "tier_name": tier_name, "scorer": scorer}
        )
    )


DEFAULT_DB_PATH = Path.home() / ".agent-trajectory-workbench" / "workbench.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    adapter_id TEXT NOT NULL,
    collection TEXT NOT NULL,
    registered_at TEXT NOT NULL,
    trajectory_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS trajectories (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    collection TEXT NOT NULL,
    adapter_id TEXT NOT NULL,
    path TEXT NOT NULL,
    locator TEXT,
    title TEXT,
    run_id TEXT,
    task_key TEXT,
    task_id TEXT,
    instruction TEXT,
    model TEXT,
    harness TEXT,
    group_key TEXT,
    group_role TEXT,
    segment INTEGER,
    outcome_status TEXT NOT NULL DEFAULT 'unknown',
    outcome_score REAL,
    outcome_reason TEXT,
    infra_failure INTEGER,
    failure_kind TEXT,
    steps INTEGER,
    tool_calls INTEGER,
    tool_errors INTEGER,
    duration_ms INTEGER,
    tokens INTEGER,
    flags TEXT NOT NULL DEFAULT '[]',
    signals TEXT NOT NULL DEFAULT '{}',
    jev_summary TEXT,
    fingerprint TEXT,
    imported_at TEXT NOT NULL,
    self_key TEXT,
    parent_key TEXT,
    parent_call_id TEXT,
    episode_head INTEGER NOT NULL DEFAULT 1,
    episode TEXT,
    extra TEXT,
    spawn_calls TEXT,
    tool_stats TEXT,
    error_templates TEXT,
    readiness TEXT,
    ready INTEGER,
    completion_tokens INTEGER,
    context_peak INTEGER,
    max_turn_output_tokens INTEGER,
    thinking_ratio REAL,
    loop_step_ratio REAL,
    design_behaviour TEXT
);
CREATE INDEX IF NOT EXISTS trajectories_collection ON trajectories(collection);
CREATE INDEX IF NOT EXISTS trajectories_task ON trajectories(task_key);
CREATE INDEX IF NOT EXISTS trajectories_group ON trajectories(group_key);
CREATE INDEX IF NOT EXISTS trajectories_source ON trajectories(source_id);
CREATE INDEX IF NOT EXISTS trajectories_episode ON trajectories(collection, episode_head);
CREATE INDEX IF NOT EXISTS trajectories_collection_group ON trajectories(collection, group_key);
CREATE TABLE IF NOT EXISTS reviews (
    trajectory_id TEXT NOT NULL,
    reviewer TEXT NOT NULL,
    predicted_status TEXT,
    human_status TEXT,
    labels TEXT NOT NULL DEFAULT '[]',
    turning_step INTEGER,
    turning_note TEXT,
    hypothesis TEXT,
    intervention TEXT,
    attribution TEXT,
    correction TEXT,
    note TEXT,
    blind INTEGER NOT NULL DEFAULT 0,
    label_details TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (trajectory_id, reviewer)
);
CREATE TABLE IF NOT EXISTS step_rows (
    rowid INTEGER PRIMARY KEY,
    trajectory_id TEXT NOT NULL,
    step INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS step_rows_trajectory ON step_rows(trajectory_id);
CREATE TABLE IF NOT EXISTS annotations (
    id INTEGER PRIMARY KEY,
    trajectory_id TEXT NOT NULL,
    step INTEGER NOT NULL,
    reviewer TEXT NOT NULL,
    note TEXT NOT NULL,
    label TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS annotations_trajectory ON annotations(trajectory_id, step);
CREATE TABLE IF NOT EXISTS jev_results (
    trajectory_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    version TEXT NOT NULL,
    fingerprint TEXT,
    model TEXT,
    input_tokens INTEGER,
    result TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (trajectory_id, kind)
);
CREATE INDEX IF NOT EXISTS trajectories_run ON trajectories(collection, run_id);
CREATE TABLE IF NOT EXISTS rewrite_batches (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    original_collection TEXT NOT NULL,
    rewritten_collection TEXT NOT NULL,
    annotations TEXT,
    plan TEXT,
    settings TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rewrite_annotations (
    batch_id TEXT NOT NULL,
    sample_id TEXT NOT NULL,
    status TEXT,
    changes INTEGER NOT NULL DEFAULT 0,
    warned INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL,
    PRIMARY KEY (batch_id, sample_id)
);
CREATE TABLE IF NOT EXISTS rewrite_summaries (
    batch_id TEXT NOT NULL,
    sample_id TEXT NOT NULL,
    key TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (batch_id, sample_id)
);
CREATE TABLE IF NOT EXISTS rewrite_verdicts (
    batch_id TEXT NOT NULL,
    sample_id TEXT NOT NULL,
    key TEXT NOT NULL,
    reviewer TEXT NOT NULL,
    kind TEXT NOT NULL,
    verdict TEXT NOT NULL,
    error_type TEXT,
    note TEXT,
    detail TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (batch_id, sample_id, key, reviewer)
);
CREATE TABLE IF NOT EXISTS v4_rewards (
    label TEXT NOT NULL,
    task_id TEXT NOT NULL,
    runs_root TEXT NOT NULL,
    work_dir TEXT NOT NULL,
    reward_path TEXT NOT NULL,
    r_value REAL,
    masked INTEGER NOT NULL DEFAULT 0,
    tier INTEGER,
    tier_name TEXT,
    seconds REAL,
    has_errors INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL,
    imported_at TEXT NOT NULL,
    PRIMARY KEY (label, task_id, runs_root)
);
CREATE INDEX IF NOT EXISTS v4_rewards_task ON v4_rewards(task_id);
"""

# The v4 reward of a trajectory row `t`: matched at read time by task id and source-path
# prefix, never by trajectory id or collection, so it survives a re-import of the
# trajectories under new ids or a new collection name. The latest import wins. A harness
# may namespace the task id ("moh-slides/b15-cor-1601"); the reward names the bare task.
V4_TASK = "(w.task_id = t.task_id OR substr(t.task_id, -length(w.task_id) - 1) = '/' || w.task_id)"
V4_MATCH = (
    f"(SELECT w.rowid FROM v4_rewards w WHERE {V4_TASK} AND "
    "(t.path = w.runs_root OR substr(t.path, 1, length(w.runs_root) + 1) = w.runs_root || '/') "
    "ORDER BY w.imported_at DESC, w.label LIMIT 1)"
)
# A trajectory with a v4 reward is judged by the reward, not by the harness's own verifier.
# The reward is a ladder: tier 0 scores nothing and each tier above it has its own range of
# R, so the tier is what is shown. Where a yes / no is needed (did it do the job?), only the
# top tier counts as done. v4_reward.status holds the same rule for Python.
V4_IS_TOP = "v4_is_top_tier(v.masked, v.r_value, v.tier, v.tier_name, json_extract(v.payload, '$.scorer'))"
V4_STATUS = (
    f"CASE WHEN v.rowid IS NULL THEN NULL WHEN v.masked OR v.r_value IS NULL THEN 'unknown' "
    f"WHEN {V4_IS_TOP} THEN 'pass' ELSE 'fail' END"
)
V4_SELECT = (
    "v.label AS v4_label, v.tier AS v4_tier, v.tier_name AS v4_tier_name, v.r_value AS v4_r, "
    "v.masked AS v4_masked, v.seconds AS v4_seconds, v.has_errors AS v4_errors, "
    f"json_extract(v.payload, '$.scorer') AS v4_scorer, "
    f"CASE WHEN v.rowid IS NULL THEN NULL ELSE {V4_IS_TOP} END AS v4_is_top, "
    f"{V4_STATUS} AS v4_status"
)

FTS_SCHEMA = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS step_text USING fts5("
    "body, content='', contentless_delete=1, tokenize='unicode61 remove_diacritics 2')"
)

TRAJECTORY_COLUMNS = (
    "id, source_id, collection, adapter_id, path, locator, title, run_id, task_key, task_id, "
    "instruction, model, harness, group_key, group_role, segment, outcome_status, "
    "outcome_score, outcome_reason, infra_failure, failure_kind, steps, tool_calls, tool_errors, "
    "duration_ms, tokens, flags, signals, jev_summary, fingerprint, imported_at, "
    "self_key, parent_key, parent_call_id, episode_head, episode, extra, spawn_calls, "
    "tool_stats, error_templates, readiness, ready, completion_tokens, context_peak, "
    "max_turn_output_tokens, thinking_ratio, loop_step_ratio, design_behaviour"
)
# Columns added after the first release; older databases get them on open.
ADDED_COLUMNS = {
    "self_key": "TEXT",
    "parent_key": "TEXT",
    "parent_call_id": "TEXT",
    "episode_head": "INTEGER NOT NULL DEFAULT 1",
    "episode": "TEXT",
    "extra": "TEXT",
    "spawn_calls": "TEXT",
    "tool_stats": "TEXT",
    "error_templates": "TEXT",
    "readiness": "TEXT",
    "ready": "INTEGER",
    "completion_tokens": "INTEGER",
    "context_peak": "INTEGER",
    "max_turn_output_tokens": "INTEGER",
    "thinking_ratio": "REAL",
    "loop_step_ratio": "REAL",
    "design_behaviour": "TEXT",
    "failure_kind": "TEXT",
}
JSON_COLUMNS = {
    "flags", "signals", "locator", "jev_summary", "episode", "extra", "spawn_calls", "tool_stats",
    "error_templates", "readiness", "design_behaviour",
}
ROLE_ORDER = {"main": 0, "segment": 1, "subagent": 2}
REVIEW_FIELDS = (
    "predicted_status",
    "human_status",
    "labels",
    "turning_step",
    "turning_note",
    "hypothesis",
    "intervention",
    "attribution",
    "correction",
    "note",
    "blind",
    "label_details",
)


def now() -> str:
    return datetime.now(UTC).isoformat()


def trajectory_id(path: Path, locator_key: str | None) -> str:
    """Stable id: sha256 of the resolved path (plus the in-file key for multi-sample files).

    Single-trajectory sources keep the id the old JSON registry used, so links survive.
    """
    material = str(path) if locator_key is None else f"{path}#{locator_key}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


class Store:
    @contextmanager
    def _locked(self):
        """The connection lock; on any error inside, roll back the open transaction.

        sqlite3 begins a transaction before a write and leaves it open when the write
        fails (e.g. "database is locked" while another process writes). Left open, it
        keeps an old snapshot, and every later write on this connection fails the same
        way: a batch then paid for Jev on every trajectory and stored none (2026-09-29).
        """
        with self._lock:
            try:
                yield
            except BaseException:
                if self._db.in_transaction:
                    self._db.rollback()
                raise

    def __init__(self, path: Path = DEFAULT_DB_PATH) -> None:
        self.path = path.expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        # Several processes share the index (the server, a CLI batch); wait for a writer
        # rather than failing after the default 5 s.
        self._db = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30)
        self._db.row_factory = sqlite3.Row
        self._db.create_function("v4_is_top_tier", 5, _sql_v4_is_top_tier, deterministic=True)
        with self._locked():
            self._db.execute("PRAGMA journal_mode=WAL")
            existing = {row[1] for row in self._db.execute("PRAGMA table_info(trajectories)")}
            migrated = False
            added_failure_kind = False
            review_columns = {row[1] for row in self._db.execute("PRAGMA table_info(reviews)")}
            if review_columns and "label_details" not in review_columns:
                self._db.execute("ALTER TABLE reviews ADD COLUMN label_details TEXT")
            if existing:
                for column, kind in ADDED_COLUMNS.items():
                    if column not in existing:
                        self._db.execute(f"ALTER TABLE trajectories ADD COLUMN {column} {kind}")
                        migrated = True
                        if column == "failure_kind":
                            added_failure_kind = True
            if added_failure_kind:
                self._backfill_failure_kind()
            # An RL run scores several rollouts of one task under one label, each with its
            # own runs_root; indexes made before that had (label, task_id) as the key.
            old_key = [row[1] for row in self._db.execute("PRAGMA table_info(v4_rewards)") if row[5]]
            if old_key and "runs_root" not in old_key:
                self._db.execute("ALTER TABLE v4_rewards RENAME TO v4_rewards_old")
                self._db.execute("DROP INDEX IF EXISTS v4_rewards_task")
            self._db.executescript(SCHEMA)
            if old_key and "runs_root" not in old_key:
                self._db.execute("INSERT INTO v4_rewards SELECT * FROM v4_rewards_old")
                self._db.execute("DROP TABLE v4_rewards_old")
                self._db.commit()
            try:
                self._db.execute(FTS_SCHEMA)
                self.text_search = True
            except sqlite3.OperationalError:
                # contentless_delete needs SQLite 3.43+; without it search is unavailable.
                self.text_search = False
            self._db.commit()
        if migrated:
            # Rows from an older build: regroup them (links that need the new adapter
            # fields appear after the next import of each source).
            for (name,) in self._db.execute("SELECT DISTINCT collection FROM trajectories").fetchall():
                self.rebuild_episodes(name)

    def _backfill_failure_kind(self) -> None:
        """Populate `failure_kind` on existing rows from stored `outcome_reason`."""
        from trajectory_workbench.adapters.common import classify_reason

        rows = self._db.execute(
            "SELECT id, outcome_status, outcome_reason FROM trajectories "
            "WHERE failure_kind IS NULL AND outcome_reason IS NOT NULL AND outcome_status != 'pass'"
        ).fetchall()
        updates = []
        for row in rows:
            classified = classify_reason(row["outcome_reason"])
            if classified and classified.get("kind"):
                updates.append((classified["kind"], row["id"]))
        if updates:
            self._db.executemany("UPDATE trajectories SET failure_kind = ? WHERE id = ?", updates)

    def close(self) -> None:
        with self._locked():
            self._db.close()

    # -- sources / trajectories -----------------------------------------------------

    def source_collection(self, source_id: str) -> str | None:
        with self._locked():
            row = self._db.execute("SELECT collection FROM sources WHERE id = ?", (source_id,)).fetchone()
        return row[0] if row else None

    def upsert_source(self, source_id: str, path: str, adapter_id: str, collection: str) -> None:
        with self._locked():
            self._db.execute(
                "INSERT INTO sources (id, path, adapter_id, collection, registered_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                "adapter_id=excluded.adapter_id, collection=excluded.collection",
                (source_id, path, adapter_id, collection, now()),
            )
            self._db.commit()

    def replace_source_trajectories(self, source_id: str, rows: list[dict[str, Any]]) -> None:
        """Swap a source's trajectory rows in one transaction.

        Reviews and Jev results live in their own tables keyed by trajectory id, so they
        survive; the Jev summary column is carried over when the source is unchanged.
        """
        with self._locked():
            previous = {
                row[0]: row[1]
                for row in self._db.execute(
                    "SELECT id, jev_summary FROM trajectories WHERE source_id = ? AND jev_summary IS NOT NULL",
                    (source_id,),
                )
            }
            fingerprints = dict(
                self._db.execute(
                    "SELECT id, fingerprint FROM trajectories WHERE source_id = ?", (source_id,)
                ).fetchall()
            )
            for row in rows:
                if row.get("jev_summary") is None and row["id"] in previous and fingerprints.get(row["id"]) == row.get("fingerprint"):
                    row["jev_summary"] = previous[row["id"]]
            self._db.execute("DELETE FROM trajectories WHERE source_id = ?", (source_id,))
            self._db.executemany(
                f"INSERT OR REPLACE INTO trajectories ({TRAJECTORY_COLUMNS}) VALUES "
                f"({', '.join('?' for _ in TRAJECTORY_COLUMNS.split(','))})",
                [self._trajectory_tuple(row) for row in rows],
            )
            self._db.execute(
                "UPDATE sources SET trajectory_count = ? WHERE id = ?", (len(rows), source_id)
            )
            self._db.commit()

    def _trajectory_tuple(self, row: dict[str, Any]) -> tuple:
        values = []
        for column in (name.strip() for name in TRAJECTORY_COLUMNS.split(",")):
            value = row.get(column)
            if column in JSON_COLUMNS and value is not None and not isinstance(value, str):
                value = json.dumps(value, ensure_ascii=False)
            if column in {"infra_failure", "ready"} and value is not None:
                value = int(bool(value))
            values.append(value)
        return tuple(values)

    def rebuild_episodes(self, collection: str) -> None:
        """Group a collection's rows into episodes and summarize each on its head row.

        An episode is one task attempt: the main trajectory, its post-compaction context
        segments and every subagent it spawned (transitively). Subagents point at their
        parent with `parent_key` (the parent's `self_key`); segments share `group_key`.
        The head is the main trajectory or first segment; when neither was imported the
        first subagent heads the episode and `head_missing` is set.

        Signals that only make sense at the end of a trajectory (no check after the last
        edit) are suppressed on segments that a later segment continues.
        """
        with self._locked():  # held throughout, so concurrent imports cannot interleave
            self._rebuild_episodes(collection)

    def _rebuild_episodes(self, collection: str) -> None:
        with self._locked():
            rows = [
                dict(row)
                for row in self._db.execute(
                    "SELECT id, group_key, group_role, segment, run_id, self_key, parent_key, steps, "
                    "tool_calls, tool_errors, tokens, duration_ms, completion_tokens, context_peak, "
                    "max_turn_output_tokens, thinking_ratio, signals, readiness FROM trajectories "
                    "WHERE collection = ?",
                    (collection,),
                )
            ]
        by_self = {row["self_key"]: row for row in rows if row["self_key"]}

        def root_key(row: dict[str, Any]) -> str:
            current, seen = row, set()
            while current.get("parent_key") in by_self and current["parent_key"] not in seen:
                seen.add(current["parent_key"])
                current = by_self[current["parent_key"]]
            if current.get("parent_key"):
                return current["parent_key"]  # the parent was not imported
            return current.get("group_key") or current.get("self_key") or "row:" + current["id"]

        episodes: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            row["signals"] = json.loads(row["signals"] or "{}")
            row["readiness"] = json.loads(row["readiness"]) if row.get("readiness") else None
            episodes.setdefault(root_key(row), []).append(row)

        updates = []
        for key, members in episodes.items():
            members.sort(key=lambda r: (ROLE_ORDER.get(r["group_role"] or "main", 0), r["segment"] or 0, r["run_id"] or ""))
            threads = [r for r in members if (r["group_role"] or "main") != "subagent"]
            subagents = [r for r in members if (r["group_role"] or "main") == "subagent"]
            head = threads[0] if threads else members[0]
            numbers = sorted({r["segment"] for r in threads if r["segment"]})
            missing = [n for n in range(1, numbers[-1] + 1) if n not in numbers] if numbers else []
            flags: dict[str, list[str]] = {"threads": [], "subagents": []}
            for row in members:
                signals = row["signals"]
                suppressed = []
                continued = row in threads and row is not threads[-1]
                if continued:
                    suppressed.extend(("no_verify", "claim_all_passed", "blind_undisclosed"))
                readiness = row["readiness"]
                if readiness:
                    # A segment that compaction cut off is expected to end mid-task.
                    for issue in readiness.get("issues", []):
                        if issue["key"] == "truncated_end":
                            issue["severity"] = "info" if continued else "block"
                            issue["continued"] = continued
                    readiness["ready"] = not any(issue["severity"] == "block" for issue in readiness.get("issues", []))
                signals["suppressed"] = suppressed
                row["flags"] = [f["key"] for f in signals.get("flags", []) if f["key"] not in suppressed]
                bucket = flags["subagents" if row in subagents else "threads"]
                bucket.extend(flag for flag in row["flags"] if flag not in bucket)
            summary = None
            if len(members) > 1 or head.get("group_key") or head.get("self_key"):
                t_chars = sum((r["signals"].get("values") or {}).get("thinking_chars") or 0 for r in threads)
                a_chars = sum((r["signals"].get("values") or {}).get("assistant_chars") or 0 for r in threads)
                ep_thinking_ratio = round(t_chars / (t_chars + a_chars), 4) if (t_chars + a_chars) > 0 else head.get("thinking_ratio")
                comp_vals = [r["completion_tokens"] for r in members if r.get("completion_tokens") is not None]
                ctx_vals = [r["context_peak"] for r in members if r.get("context_peak") is not None]
                turn_vals = [r["max_turn_output_tokens"] for r in members if r.get("max_turn_output_tokens") is not None]
                summary = {
                    "key": key,
                    "members": len(members),
                    "threads": len(threads),
                    "segments": numbers,
                    "missing_segments": missing,
                    "subagents": len(subagents),
                    "head_missing": not threads,
                    "steps": sum(r["steps"] or 0 for r in members),
                    "tool_calls": sum(r["tool_calls"] or 0 for r in members),
                    "tool_errors": sum(r["tool_errors"] or 0 for r in members),
                    "tokens": sum(r["tokens"] or 0 for r in members) or None,
                    "completion_tokens": sum(comp_vals) if comp_vals else None,
                    "context_peak": max(ctx_vals) if ctx_vals else None,
                    "max_turn_output_tokens": max(turn_vals) if turn_vals else None,
                    "thinking_ratio": ep_thinking_ratio,
                    "duration_ms": sum(r["duration_ms"] or 0 for r in threads) or None,
                    "flags": flags["threads"],
                    "subagent_flags": flags["subagents"],
                }
            for row in members:
                updates.append((
                    key if (len(members) > 1 or row.get("group_key") or row.get("self_key")) else None,
                    int(row is head),
                    json.dumps(summary, ensure_ascii=False) if row is head and summary else None,
                    json.dumps(row["flags"]),
                    json.dumps(row["signals"], ensure_ascii=False),
                    json.dumps(row["readiness"], ensure_ascii=False) if row["readiness"] else None,
                    None if not row["readiness"] else int(row["readiness"]["ready"]),
                    row["id"],
                ))
        with self._locked():
            self._db.executemany(
                "UPDATE trajectories SET group_key = ?, episode_head = ?, episode = ?, flags = ?, signals = ?, "
                "readiness = ?, ready = ? WHERE id = ?",
                updates,
            )
            self._db.commit()

    # -- full-text step index ------------------------------------------------------------

    def replace_step_text(self, trajectory_ids: set[str], entries: list[tuple[str, int, str]]) -> None:
        """Replace the text index of these trajectories with (trajectory_id, step, body)
        entries (bodies already tokenizer-ready), in one transaction."""
        if not trajectory_ids or not self.text_search:
            return
        with self._locked():
            ids = list(trajectory_ids)
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                marks = ", ".join("?" for _ in chunk)
                self._db.execute(f"DELETE FROM step_text WHERE rowid IN (SELECT rowid FROM step_rows WHERE trajectory_id IN ({marks}))", chunk)
                self._db.execute(f"DELETE FROM step_rows WHERE trajectory_id IN ({marks})", chunk)
            for trajectory_id, step, body in entries:
                cursor = self._db.execute(
                    "INSERT INTO step_rows (trajectory_id, step) VALUES (?, ?)", (trajectory_id, step)
                )
                self._db.execute("INSERT INTO step_text (rowid, body) VALUES (?, ?)", (cursor.lastrowid, body))
            self._db.commit()

    def prune_step_text(self) -> int:
        """Drop text of trajectories that no longer exist (a source shrank, or an import
        died after indexing text but before writing its rows)."""
        if not self.text_search:
            return 0
        with self._locked():
            orphans = [row[0] for row in self._db.execute(
                "SELECT r.rowid FROM step_rows r LEFT JOIN trajectories t ON t.id = r.trajectory_id WHERE t.id IS NULL"
            )]
            for start in range(0, len(orphans), 500):
                chunk = orphans[start : start + 500]
                marks = ", ".join("?" for _ in chunk)
                self._db.execute(f"DELETE FROM step_text WHERE rowid IN ({marks})", chunk)
                self._db.execute(f"DELETE FROM step_rows WHERE rowid IN ({marks})", chunk)
            self._db.commit()
        return len(orphans)

    def search_steps(self, match: str, collection: str | None, limit: int) -> list[dict[str, Any]]:
        if not self.text_search:
            raise ValueError(f"full-text search needs SQLite 3.43 or newer (this Python has {sqlite3.sqlite_version})")
        sql = (
            "SELECT r.trajectory_id, r.step, bm25(step_text) AS score FROM step_text "
            "JOIN step_rows r ON r.rowid = step_text.rowid "
            "JOIN trajectories t ON t.id = r.trajectory_id WHERE step_text MATCH ?"
        )
        params: list[Any] = [match]
        if collection:
            sql += " AND t.collection = ?"
            params.append(collection)
        sql += " ORDER BY score LIMIT ?"
        params.append(limit)
        with self._locked():
            rows = self._db.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def collection_contents(self, collection: str) -> dict[str, int]:
        """What `remove_collection` would delete, counted without deleting anything."""
        scope = "trajectory_id IN (SELECT id FROM trajectories WHERE collection = ?)"
        with self._locked():
            count = lambda sql: self._db.execute(sql, (collection,)).fetchone()[0] or 0  # noqa: E731
            return {
                "trajectories": count("SELECT COUNT(*) FROM trajectories WHERE collection = ?"),
                "reviews": count(f"SELECT COUNT(*) FROM reviews WHERE {scope}"),
                "annotations": count(f"SELECT COUNT(*) FROM annotations WHERE {scope}"),
                "jev_results": count(f"SELECT COUNT(*) FROM jev_results WHERE {scope}"),
                "jev_input_tokens": count(f"SELECT SUM(input_tokens) FROM jev_results WHERE {scope}"),
                "sources": count("SELECT COUNT(*) FROM sources WHERE collection = ?"),
            }

    def remove_collection(self, collection: str) -> dict[str, int]:
        """Delete a collection from the index: its trajectory rows, sources, text index,
        Jev results, annotations and reviews. Source files are never touched."""
        with self._locked():
            ids = [row[0] for row in self._db.execute("SELECT id FROM trajectories WHERE collection = ?", (collection,))]
            counts = {"trajectories": len(ids), "reviews": 0, "annotations": 0, "jev_results": 0, "text_rows": 0}
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                marks = ", ".join("?" for _ in chunk)
                if self.text_search:
                    rowids = [row[0] for row in self._db.execute(f"SELECT rowid FROM step_rows WHERE trajectory_id IN ({marks})", chunk)]
                    counts["text_rows"] += len(rowids)
                    for part in range(0, len(rowids), 500):
                        piece = rowids[part : part + 500]
                        self._db.execute(f"DELETE FROM step_text WHERE rowid IN ({', '.join('?' for _ in piece)})", piece)
                    self._db.execute(f"DELETE FROM step_rows WHERE trajectory_id IN ({marks})", chunk)
                counts["reviews"] += self._db.execute(f"DELETE FROM reviews WHERE trajectory_id IN ({marks})", chunk).rowcount
                counts["annotations"] += self._db.execute(f"DELETE FROM annotations WHERE trajectory_id IN ({marks})", chunk).rowcount
                counts["jev_results"] += self._db.execute(f"DELETE FROM jev_results WHERE trajectory_id IN ({marks})", chunk).rowcount
            self._db.execute("DELETE FROM trajectories WHERE collection = ?", (collection,))
            counts["sources"] = self._db.execute("DELETE FROM sources WHERE collection = ?", (collection,)).rowcount
            self._db.commit()
        return counts

    def list_sources(self, check_exists: bool = True) -> list[dict[str, Any]]:
        """Registered sources. `available` costs one stat per source; a caller that only
        needs to know what is registered passes check_exists=False."""
        with self._locked():
            rows = self._db.execute("SELECT * FROM sources ORDER BY registered_at").fetchall()
        if not check_exists:
            return [dict(row) for row in rows]
        return [
            {**dict(row), "available": Path(row["path"]).exists()} for row in rows
        ]

    def get_trajectory(self, trajectory_id: str) -> dict[str, Any] | None:
        with self._locked():
            row = self._db.execute(
                "SELECT * FROM trajectories WHERE id = ?", (trajectory_id,)
            ).fetchone()
        return self._decode(row) if row else None

    def query_trajectories(
        self,
        *,
        collection: str | None = None,
        outcome: str | None = None,
        flag: str | None = None,
        label: str | None = None,
        reviewed: bool | None = None,
        reviewer: str = "me",
        search: str | None = None,
        task_key: str | None = None,
        task_id: str | None = None,
        group_key: str | None = None,
        roles: Iterable[str] | None = None,
        episodes: bool = False,
        ready: bool | None = None,
        issue: str | None = None,
        jev_flag: str | None = None,
        v4_tier: str | None = None,
        v4_errors: bool | None = None,
        v4_r_min: float | None = None,
        v4_r_max: float | None = None,
        v4_check: str | None = None,
        v4_masked_reason: str | None = None,
        failure_kind: str | None = None,
        sort: str = "imported",
        offset: int = 0,
        limit: int | None = 100,
    ) -> tuple[int, list[dict[str, Any]]]:
        """Filtered trajectories; `limit=None` returns every match (exports)."""
        clauses: list[str] = []
        params: list[Any] = [reviewer]
        if collection:
            clauses.append("t.collection = ?")
            params.append(collection)
        if outcome:
            clauses.append(f"COALESCE({V4_STATUS}, t.outcome_status) = ?")
            params.append(outcome)
        if episodes:
            clauses.append("t.episode_head = 1")
        if ready is not None:
            clauses.append("t.ready = ?")
            params.append(int(ready))
        if issue:
            clauses.append("EXISTS (SELECT 1 FROM json_each(json_extract(t.readiness, '$.issues')) WHERE json_extract(json_each.value, '$.key') = ?)")
            params.append(issue)
        if jev_flag:
            # Steps Jev flagged; for an episode, in any member (segments, subagents).
            flagged = "json_extract(m.jev_summary, '$.flag_counts.\"' || ? || '\"') > 0"
            if episodes:
                # Two branches instead of COALESCE(group_key, id) on both sides, which no
                # index can serve (20k rows: 33 s -> 0.01 s).
                clauses.append(
                    "(EXISTS (SELECT 1 FROM trajectories m WHERE t.group_key IS NOT NULL AND m.collection = t.collection "
                    "AND m.group_key = t.group_key AND " + flagged + ") "
                    "OR EXISTS (SELECT 1 FROM trajectories m WHERE t.group_key IS NULL AND m.id = t.id AND " + flagged + "))"
                )
                params.append(jev_flag)
            else:
                clauses.append("EXISTS (SELECT 1 FROM trajectories m WHERE m.id = t.id AND " + flagged + ")")
            params.append(jev_flag)
        if flag:
            flag_list = [part.strip() for part in str(flag).split(",") if part.strip()]
            for item_flag in flag_list:
                if episodes:
                    # An episode matches when any member has the flag (subagent-only flags too).
                    clauses.append(
                        "(EXISTS (SELECT 1 FROM json_each(COALESCE(json_extract(t.episode, '$.flags'), t.flags)) WHERE json_each.value = ?) "
                        "OR EXISTS (SELECT 1 FROM json_each(COALESCE(json_extract(t.episode, '$.subagent_flags'), '[]')) WHERE json_each.value = ?))"
                    )
                    params.extend([item_flag, item_flag])
                else:
                    clauses.append("EXISTS (SELECT 1 FROM json_each(t.flags) WHERE json_each.value = ?)")
                    params.append(item_flag)
        if label:
            if episodes:
                clauses.append("EXISTS (SELECT 1 FROM json_each(r.label_sets) a, json_each(a.value) b WHERE b.value = ?)")
            else:
                clauses.append("EXISTS (SELECT 1 FROM json_each(r.labels) WHERE json_each.value = ?)")
            params.append(label)
        if reviewed is True:
            clauses.append("r.reviewed_at IS NOT NULL")
        elif reviewed is False:
            clauses.append("r.reviewed_at IS NULL")
        if search:
            # The text is matched literally: % and _ in it are not wildcards.
            literal = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = "LIKE ? ESCAPE '\\'"
            clauses.append(f"(t.title {like} OR t.instruction {like} OR t.run_id {like} OR t.task_id {like})")
            params.extend([f"%{literal}%"] * 4)
        if task_key:
            clauses.append("t.task_key = ?")
            params.append(task_key)
        if task_id:
            clauses.append("(t.task_id = ? OR t.task_key = ? OR substr(t.task_id, -length(?) - 1) = '/' || ?)")
            params.extend([task_id, task_id, task_id, task_id])
        if group_key:
            clauses.append("t.group_key = ?")
            params.append(group_key)
        if v4_tier == "none":
            clauses.append("v.rowid IS NULL")
        elif v4_tier == "any":
            clauses.append("v.rowid IS NOT NULL")
        elif v4_tier == "masked":
            clauses.append("(v.masked = 1 OR (v.rowid IS NOT NULL AND v.r_value IS NULL))")
        elif v4_tier == "top":
            clauses.append(f"v.rowid IS NOT NULL AND v.masked = 0 AND v.r_value IS NOT NULL AND {V4_IS_TOP} = 1")
        elif v4_tier in ("not_top", "lt4"):
            clauses.append(f"v.rowid IS NOT NULL AND v.masked = 0 AND v.r_value IS NOT NULL AND {V4_IS_TOP} = 0")
        elif v4_tier not in (None, ""):
            clauses.append("v.masked = 0 AND v.r_value IS NOT NULL AND v.tier = ?")
            params.append(int(v4_tier))
        if v4_errors is not None:
            clauses.append("v.rowid IS NOT NULL AND v.has_errors = ?")
            params.append(int(v4_errors))
        if v4_r_min is not None:
            clauses.append("v.r_value >= ?")
            params.append(float(v4_r_min))
        if v4_r_max is not None:
            clauses.append("v.r_value <= ?")
            params.append(float(v4_r_max))
        if v4_check:
            # Decks on which every listed reward check failed (comma-separated intersection).
            for check_item in [part.strip() for part in str(v4_check).split(",") if part.strip()]:
                clauses.append(
                    "EXISTS (SELECT 1 FROM json_each(v.payload, '$.failed') f WHERE json_extract(f.value, '$.id') = ?)"
                )
                params.append(check_item)
        if v4_masked_reason:
            clauses.append(
                "v.masked = 1 AND ("
                "CASE "
                "WHEN NULLIF(TRIM(COALESCE(json_extract(v.payload, '$.failed_stage'), '')), '') IS NOT NULL "
                "THEN TRIM(json_extract(v.payload, '$.failed_stage')) "
                "WHEN json_extract(v.payload, '$.deck_fault') IS NOT NULL "
                "AND json_extract(v.payload, '$.deck_fault') NOT IN ('', '[]', '{}', 0) "
                "THEN 'deck_fault' "
                "WHEN NULLIF(TRIM(COALESCE(json_extract(v.payload, '$.unknown[0].reason'), '')), '') IS NOT NULL "
                "THEN TRIM(json_extract(v.payload, '$.unknown[0].reason')) "
                "WHEN json_extract(v.payload, '$.timing.L3_dropped') = 1 THEN 'L3_dropped' "
                "WHEN json_extract(v.payload, '$.timing.retried') = 1 THEN 'retried' "
                "ELSE 'unknown' END) = ?"
            )
            params.append(v4_masked_reason)
        if failure_kind:
            if failure_kind == "other":
                clauses.append("t.outcome_status = 'error' AND t.failure_kind IS NULL")
            elif failure_kind == "any":
                clauses.append("(t.failure_kind IS NOT NULL OR t.outcome_status = 'error')")
            else:
                clauses.append("t.failure_kind = ?")
                params.append(failure_kind)
        role_list = [role for role in (roles or []) if role]
        if role_list:
            clauses.append(
                "COALESCE(t.group_role, 'main') IN (" + ", ".join("?" for _ in role_list) + ")"
            )
            params.extend(role_list)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        steps = "COALESCE(json_extract(t.episode, '$.steps'), t.steps)" if episodes else "t.steps"
        errors = "COALESCE(json_extract(t.episode, '$.tool_errors'), t.tool_errors)" if episodes else "t.tool_errors"
        tokens_col = "COALESCE(json_extract(t.episode, '$.tokens'), t.tokens)" if episodes else "t.tokens"
        completion_col = "COALESCE(json_extract(t.episode, '$.completion_tokens'), t.completion_tokens)" if episodes else "t.completion_tokens"
        duration_col = "COALESCE(json_extract(t.episode, '$.duration_ms'), t.duration_ms)" if episodes else "t.duration_ms"
        thinking_col = "COALESCE(json_extract(t.episode, '$.thinking_ratio'), t.thinking_ratio)" if episodes else "t.thinking_ratio"
        order = {
            "imported": "t.imported_at DESC, t.rowid",
            "steps": f"{steps} DESC",
            "errors": f"{errors} DESC",
            "tokens": f"{tokens_col} IS NULL, {tokens_col} DESC, t.rowid",
            "completion_tokens": f"{completion_col} IS NULL, {completion_col} DESC, t.rowid",
            "duration": f"{duration_col} IS NULL, {duration_col} DESC, t.rowid",
            "thinking_ratio": f"{thinking_col} IS NULL, {thinking_col} DESC, t.rowid",
            "title": "t.title",
            # Trajectories without a v4 reward (and masked R) sort last either way.
            "v4_r": "v.r_value IS NULL, v.r_value DESC, t.rowid",
            "v4_r_asc": "v.r_value IS NULL, v.r_value, t.rowid",
            "v4_tier": f"v.tier IS NULL, v.masked, {V4_IS_TOP} DESC, v.tier DESC, v.r_value DESC, t.rowid",
            "v4_seconds": "v.seconds IS NULL, v.seconds DESC, t.rowid",
            "task": "t.task_key, t.group_key, t.segment",
            "episode": "t.group_key, CASE COALESCE(t.group_role, 'main') WHEN 'main' THEN 0 WHEN 'segment' THEN 1 ELSE 2 END, t.segment, t.run_id",
        }.get(sort, "t.rowid")
        if episodes:
            # A review of any member (a segment, a subagent) counts for the episode; the
            # latest review supplies the status, labels are pooled.
            base = (
                "FROM trajectories t LEFT JOIN (SELECT m.collection AS c, COALESCE(m.group_key, m.id) AS ek, "
                "MAX(x.updated_at) AS reviewed_at, x.human_status AS human_status, "
                "json_group_array(json(x.labels)) AS label_sets FROM reviews x "
                "JOIN trajectories m ON m.id = x.trajectory_id WHERE x.reviewer = ? GROUP BY c, ek) r "
                "ON r.c = t.collection AND r.ek = COALESCE(t.group_key, t.id) "
                f"LEFT JOIN v4_rewards v ON v.rowid = {V4_MATCH} " + where
            )
            select = "t.*, r.human_status AS review_status, r.label_sets AS review_label_sets, r.reviewed_at AS reviewed_at, " + V4_SELECT
        else:
            base = (
                "FROM trajectories t LEFT JOIN (SELECT trajectory_id, human_status, labels, updated_at AS reviewed_at "
                "FROM reviews WHERE reviewer = ?) r ON r.trajectory_id = t.id "
                f"LEFT JOIN v4_rewards v ON v.rowid = {V4_MATCH} " + where
            )
            select = "t.*, r.human_status AS review_status, r.labels AS review_labels, r.reviewed_at AS reviewed_at, " + V4_SELECT
        with self._locked():
            total = self._db.execute(f"SELECT COUNT(*) {base}", params).fetchone()[0]
            if limit is None:
                rows = self._db.execute(f"SELECT {select} {base} ORDER BY {order}", params).fetchall()
            else:
                rows = self._db.execute(
                    f"SELECT {select} {base} ORDER BY {order} LIMIT ? OFFSET ?",
                    params + [min(1000, max(1, limit)), max(0, offset)],
                ).fetchall()
        items = [self._decode(row) for row in rows]
        for item in items:
            if "review_label_sets" in item:
                sets = item.pop("review_label_sets") or []
                item["review_labels"] = sorted({label for labels in sets if isinstance(labels, list) for label in labels})
        return total, items

    def all_trajectories(
        self, collection: str | None = None, *, columns: Iterable[str] | None = None
    ) -> list[dict[str, Any]]:
        """Every trajectory row (optionally only some columns, which is much faster on
        large collections than decoding the signals JSON of each row)."""
        known = {name.strip() for name in TRAJECTORY_COLUMNS.split(",")}
        wanted = [name for name in (columns or []) if name in known]
        sql = "SELECT " + (", ".join(wanted) if wanted else "*") + " FROM trajectories"
        clauses: list[str] = []
        params: list[Any] = []
        if collection:
            clauses.append("collection = ?")
            params.append(collection)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        with self._locked():
            rows = self._db.execute(sql, params).fetchall()
        return [self._decode(row) for row in rows]

    def collections(self, reviewer: str | None = None) -> list[dict[str, Any]]:
        with self._locked():
            rows = self._db.execute(
                # Outcome counts are per episode (head rows); `total` counts every trajectory.
                "SELECT collection, COUNT(*) AS total, SUM(episode_head) AS episodes, "
                "SUM(episode_head AND outcome_status = 'pass') AS pass, SUM(episode_head AND outcome_status = 'fail') AS fail, "
                "SUM(episode_head AND outcome_status = 'partial') AS partial, SUM(episode_head AND outcome_status = 'error') AS error, "
                "SUM(episode_head AND outcome_status = 'unknown') AS unknown, "
                "COUNT(DISTINCT adapter_id) AS adapters, GROUP_CONCAT(DISTINCT adapter_id) AS adapter_ids, "
                "MAX(imported_at) AS imported_at "
                "FROM trajectories GROUP BY collection ORDER BY MAX(imported_at) DESC"
            ).fetchall()
            # Reviewed episodes (a review of any member counts once), matching `episodes`.
            # With a reviewer, only that person's reviews: the list, the read filter and the
            # queue count the same way.
            reviewed = dict(
                self._db.execute(
                    "SELECT t.collection, COUNT(DISTINCT COALESCE(t.group_key, t.id)) FROM reviews r JOIN trajectories t "
                    "ON t.id = r.trajectory_id " + ("WHERE r.reviewer = ? " if reviewer else "") + "GROUP BY t.collection",
                    (reviewer,) if reviewer else (),
                ).fetchall()
            )
        return [{**dict(row), "reviewed": reviewed.get(row["collection"], 0)} for row in rows]

    def set_jev_summary(self, trajectory_id: str, summary: dict[str, Any]) -> None:
        with self._locked():
            self._db.execute(
                "UPDATE trajectories SET jev_summary = ? WHERE id = ?",
                (json.dumps(summary, ensure_ascii=False), trajectory_id),
            )
            self._db.commit()

    def _decode(self, row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        for key in (*JSON_COLUMNS, "review_labels", "review_label_sets"):
            if isinstance(item.get(key), str):
                try:
                    item[key] = json.loads(item[key])
                except json.JSONDecodeError:
                    pass
        for key in ("infra_failure", "ready", "v4_masked", "v4_errors", "v4_is_top"):
            if item.get(key) is not None:
                item[key] = bool(item[key])
        return item

    # -- v4 rewards ------------------------------------------------------------------

    def replace_v4_rewards(self, label: str, rows: list[dict[str, Any]]) -> int:
        """Swap one label's reward rows in one transaction; other labels, trajectory rows
        and reviews are untouched. Returns how many rows the label had before."""
        stamp = now()
        with self._locked():
            removed = self._db.execute("DELETE FROM v4_rewards WHERE label = ?", (label,)).rowcount
            self._db.executemany(
                "INSERT INTO v4_rewards (label, task_id, runs_root, work_dir, reward_path, r_value, masked, tier, "
                "tier_name, seconds, has_errors, payload, imported_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        label, row["task_id"], row["runs_root"], row["work_dir"], row["reward_path"], row.get("R"),
                        int(bool(row.get("masked"))), row.get("tier"), row.get("tier_name"), row.get("seconds"),
                        int(bool(row.get("has_errors"))), json.dumps(row, ensure_ascii=False), stamp,
                    )
                    for row in rows
                ],
            )
            self._db.commit()
        return removed

    def v4_reward_for(self, task_id: str | None, path: str) -> dict[str, Any] | None:
        """The reward matching a trajectory's task id and source path (latest import)."""
        if not task_id:
            return None
        with self._locked():
            row = self._db.execute(
                f"SELECT v.label, v.payload, v.imported_at FROM (SELECT ? AS task_id, ? AS path) t "
                f"JOIN v4_rewards v ON v.rowid = {V4_MATCH}",
                (task_id, path),
            ).fetchone()
        if row is None:
            return None
        return {**json.loads(row["payload"]), "label": row["label"], "imported_at": row["imported_at"]}

    def trajectories_for_task(self, task_id: str) -> list[dict[str, Any]]:
        with self._locked():
            rows = self._db.execute(
                "SELECT id, path FROM trajectories WHERE task_id = ? OR substr(task_id, -length(?) - 1) = '/' || ?",
                (task_id, task_id, task_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def v4_reward(self, label: str, task_id: str) -> dict[str, Any] | None:
        with self._locked():
            row = self._db.execute(
                "SELECT payload FROM v4_rewards WHERE label = ? AND task_id = ? ORDER BY runs_root LIMIT 1", (label, task_id)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def v4_rewards_all(self) -> list[dict[str, Any]]:
        """Every v4 reward row in match-precedence order (latest import, then label)."""
        with self._locked():
            rows = self._db.execute(
                "SELECT label, task_id, runs_root, r_value, masked, tier, tier_name, seconds, has_errors, payload "
                "FROM v4_rewards ORDER BY imported_at DESC, label"
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def match_v4_rewards(
        trajectories: list[dict[str, Any]], rewards: list[dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """O(N + M) equivalent of `V4_MATCH` for batch stats and run views.

        Returns `{trajectory_id: reward_row}` (with `payload` still as JSON string or dict
        as supplied in `rewards`)."""
        if not trajectories or not rewards:
            return {}
        by_task: dict[str, list[tuple[int, dict[str, Any]]]] = {}
        for rank, rw in enumerate(rewards):
            tid = rw.get("task_id")
            if tid:
                by_task.setdefault(tid, []).append((rank, rw))
        if not by_task:
            return {}
        matched: dict[str, dict[str, Any]] = {}
        for row in trajectories:
            t_tid = row.get("task_id")
            if not t_tid:
                continue
            t_path = row.get("path") or ""
            # Exact task_id or any suffix after '/' (same rule as store.V4_TASK).
            candidates = [t_tid]
            pos = t_tid.find("/")
            while pos >= 0:
                candidates.append(t_tid[pos + 1 :])
                pos = t_tid.find("/", pos + 1)
            best_rank = None
            best_rw = None
            for cand in candidates:
                bucket = by_task.get(cand)
                if not bucket:
                    continue
                for rank, rw in bucket:
                    if best_rank is not None and rank >= best_rank:
                        break
                    root = rw["runs_root"]
                    if t_path == root or (len(t_path) > len(root) and t_path.startswith(root) and t_path[len(root)] == "/"):
                        best_rank = rank
                        best_rw = rw
                        break
            if best_rw is not None:
                matched[row["id"]] = best_rw
        return matched

    def episode_stats_rows(self, collections: list[str] | None = None) -> list[dict[str, Any]]:
        """Episode head rows with only the columns stats / compare / run views need
        (avoids reading and decoding the full `signals`, `readiness` and `instruction` blobs)."""
        sql = (
            "SELECT id, collection, path, title, run_id, task_key, task_id, outcome_status, outcome_reason, "
            "infra_failure, failure_kind, steps, tool_calls, tool_errors, duration_ms, tokens, "
            "completion_tokens, context_peak, max_turn_output_tokens, thinking_ratio, "
            "loop_step_ratio, flags, episode, design_behaviour, jev_summary, imported_at, "
            "COALESCE(json_extract(signals, '$.values.sandbox_slides_task'), 0) AS sandbox_slides_task "
            "FROM trajectories WHERE episode_head = 1"
        )
        params: list[Any] = []
        if collections is not None:
            names = [c for c in collections if c]
            if not names:
                return []
            marks = ", ".join("?" for _ in names)
            sql += f" AND collection IN ({marks})"
            params.extend(names)
        with self._locked():
            rows = self._db.execute(sql, params).fetchall()
        out = []
        for row in rows:
            item = self._decode(row)
            item["sandbox_slides_task"] = bool(item.get("sandbox_slides_task"))
            out.append(item)
        return out

    def episode_head_map(self, collection: str | None = None) -> dict[str, str]:
        """Map every trajectory id to its episode head id (lightweight, no JSON decoding)."""
        sql = "SELECT id, collection, group_key, episode_head FROM trajectories"
        params: tuple[Any, ...] = ()
        if collection:
            sql += " WHERE collection = ?"
            params = (collection,)
        with self._locked():
            rows = self._db.execute(sql, params).fetchall()
        heads: dict[tuple[str, str], str] = {}
        for row in rows:
            if row["episode_head"]:
                heads[(row["collection"], row["group_key"] or row["id"])] = row["id"]
        return {row["id"]: heads.get((row["collection"], row["group_key"] or row["id"]), row["id"]) for row in rows}

    def episode_head_paths(self) -> list[dict[str, Any]]:
        """Minimal columns of every episode head for auto-detecting RL runs."""
        with self._locked():
            rows = self._db.execute(
                "SELECT id, collection, task_id, path FROM trajectories WHERE episode_head = 1"
            ).fetchall()
        return [dict(row) for row in rows]

    def v4_decks(self, collection: str | None = None) -> list[dict[str, Any]]:
        """The reward of every episode that has one: [{id, reward}], one per episode head."""
        with self._locked():
            rewards = self._db.execute(
                "SELECT label, task_id, runs_root, payload FROM v4_rewards ORDER BY imported_at DESC, label"
            ).fetchall()
            if not rewards:
                return []
            trajs = self._db.execute(
                "SELECT id, task_id, path FROM trajectories WHERE episode_head = 1"
                + (" AND collection = ?" if collection else ""),
                (collection,) if collection else (),
            ).fetchall()
        matched = self.match_v4_rewards([dict(r) for r in trajs], [dict(r) for r in rewards])
        return [{"id": tid, "reward": json.loads(rw["payload"])} for tid, rw in matched.items()]

    def v4_labels(self) -> list[dict[str, Any]]:
        with self._locked():
            rows = self._db.execute(
                # An RL run has one runs_root per rollout: show what they share, their parent.
                "SELECT label, CASE WHEN COUNT(DISTINCT runs_root) = 1 THEN MIN(runs_root) "
                "ELSE rtrim(rtrim(MIN(runs_root), replace(MIN(runs_root), '/', '')), '/') END AS runs_root, "
                "COUNT(*) AS decks, SUM(masked) AS masked, MAX(imported_at) AS imported_at "
                "FROM v4_rewards GROUP BY label ORDER BY MAX(imported_at) DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    # -- task x collection matrix -------------------------------------------------------

    def collections_sharing_tasks(self) -> list[str]:
        """Collections with at least one episode whose task_key also has an episode in another
        collection, most recently imported first (the sidebar's order)."""
        with self._locked():
            rows = self._db.execute(
                "SELECT collection FROM trajectories WHERE episode_head = 1 AND task_key IN ("
                "SELECT task_key FROM trajectories WHERE episode_head = 1 AND task_key IS NOT NULL "
                "GROUP BY task_key HAVING COUNT(DISTINCT collection) > 1) "
                "GROUP BY collection ORDER BY MAX(imported_at) DESC, collection"
            ).fetchall()
        return [row[0] for row in rows]

    def matrix_rows(self, collections: list[str]) -> list[dict[str, Any]]:
        """Every episode head of `collections` with its episode-wide numbers and its v4 reward
        (when it has one), in one query: task_key, then newest import first. Rows with no
        task_key are included (the caller counts them); the first 1920x1080 still is read out
        of the reward payload here so the payload itself is never decoded."""
        if not collections:
            return []
        marks = ", ".join("?" for _ in collections)
        with self._locked():
            rows = self._db.execute(
                "SELECT t.id, t.collection, t.task_key, t.task_id, t.title, t.outcome_status, "
                "COALESCE(json_extract(t.episode, '$.steps'), t.steps) AS steps, "
                "COALESCE(json_extract(t.episode, '$.tool_errors'), t.tool_errors) AS tool_errors, "
                "COALESCE(json_extract(t.episode, '$.duration_ms'), t.duration_ms) AS duration_ms, "
                f"{V4_SELECT}, v.task_id AS v4_task_id, "
                "json_extract(v.payload, '$.stills.\"1920x1080\"[0]') AS v4_still "
                f"FROM trajectories t LEFT JOIN v4_rewards v ON v.rowid = {V4_MATCH} "
                f"WHERE t.episode_head = 1 AND t.collection IN ({marks}) "
                "ORDER BY t.task_key, t.imported_at DESC, t.rowid DESC",
                list(collections),
            ).fetchall()
        return [self._decode(row) for row in rows]

    # -- reviews ----------------------------------------------------------------------

    def get_review(self, trajectory_id: str, reviewer: str) -> dict[str, Any] | None:
        with self._locked():
            row = self._db.execute(
                "SELECT * FROM reviews WHERE trajectory_id = ? AND reviewer = ?",
                (trajectory_id, reviewer),
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["labels"] = json.loads(item["labels"] or "[]")
        item["label_details"] = json.loads(item.get("label_details") or "{}")
        item["blind"] = bool(item["blind"])
        return item

    def save_review(self, trajectory_id: str, reviewer: str, fields: dict[str, Any]) -> dict[str, Any]:
        # One lock for read-merge-write: the UI saves partial field sets, and two saves
        # that both read first would drop each other's fields.
        with self._locked():
            existing = self.get_review(trajectory_id, reviewer) or {}
            merged = {key: existing.get(key) for key in REVIEW_FIELDS}
            merged.update({key: value for key, value in fields.items() if key in REVIEW_FIELDS})
            merged["labels"] = json.dumps(list(merged.get("labels") or []), ensure_ascii=False)
            merged["label_details"] = json.dumps(merged.get("label_details") or {}, ensure_ascii=False)
            merged["blind"] = int(bool(merged.get("blind")))
            stamp = now()
            with self._locked():
                self._db.execute(
                    "INSERT INTO reviews (trajectory_id, reviewer, "
                    + ", ".join(REVIEW_FIELDS)
                    + ", created_at, updated_at) VALUES (?, ?, "
                    + ", ".join("?" for _ in REVIEW_FIELDS)
                    + ", ?, ?) ON CONFLICT(trajectory_id, reviewer) DO UPDATE SET "
                    + ", ".join(f"{key}=excluded.{key}" for key in REVIEW_FIELDS)
                    + ", updated_at=excluded.updated_at",
                    (trajectory_id, reviewer, *[merged[key] for key in REVIEW_FIELDS], existing.get("created_at") or stamp, stamp),
                )
                self._db.commit()
            return self.get_review(trajectory_id, reviewer) or {}

    def delete_review(self, trajectory_id: str, reviewer: str) -> None:
        with self._locked():
            self._db.execute(
                "DELETE FROM reviews WHERE trajectory_id = ? AND reviewer = ?", (trajectory_id, reviewer)
            )
            self._db.commit()

    def reviews(self, collection: str | None = None, reviewer: str | None = None) -> list[dict[str, Any]]:
        sql = (
            "SELECT r.*, t.collection, t.title, t.run_id, t.task_key, t.task_id, t.model, "
            "t.harness, t.adapter_id, t.path, t.locator, t.outcome_status, t.outcome_score, "
            "t.outcome_reason, t.steps, t.flags, t.group_role "
            "FROM reviews r JOIN trajectories t ON t.id = r.trajectory_id"
        )
        clauses, params = [], []
        if collection:
            clauses.append("t.collection = ?")
            params.append(collection)
        if reviewer:
            clauses.append("r.reviewer = ?")
            params.append(reviewer)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY r.updated_at"
        with self._locked():
            rows = self._db.execute(sql, params).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            for key in ("labels", "flags", "locator", "label_details"):
                if isinstance(item.get(key), str):
                    item[key] = json.loads(item[key])
            item["blind"] = bool(item["blind"])
            result.append(item)
        return result

    # -- step annotations -------------------------------------------------------------

    def annotations(self, trajectory_id: str, reviewer: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM annotations WHERE trajectory_id = ?"
        params: list[Any] = [trajectory_id]
        if reviewer:
            sql += " AND reviewer = ?"
            params.append(reviewer)
        with self._locked():
            rows = self._db.execute(sql + " ORDER BY step, id", params).fetchall()
        return [dict(row) for row in rows]

    def save_annotation(self, trajectory_id: str, reviewer: str, step: int, note: str, label: str | None, annotation_id: int | None = None) -> dict[str, Any]:
        stamp = now()
        with self._locked():
            if annotation_id is None:
                cursor = self._db.execute(
                    "INSERT INTO annotations (trajectory_id, step, reviewer, note, label, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (trajectory_id, step, reviewer, note, label, stamp, stamp),
                )
                annotation_id = cursor.lastrowid
            else:
                cursor = self._db.execute(
                    "UPDATE annotations SET note = ?, label = ?, updated_at = ? WHERE id = ? AND trajectory_id = ? AND reviewer = ?",
                    (note, label, stamp, annotation_id, trajectory_id, reviewer),
                )
                if cursor.rowcount == 0:
                    raise KeyError(annotation_id)
            self._db.commit()
            row = self._db.execute("SELECT * FROM annotations WHERE id = ?", (annotation_id,)).fetchone()
        return dict(row)

    def delete_annotation(self, trajectory_id: str, reviewer: str, annotation_id: int) -> None:
        with self._locked():
            cursor = self._db.execute(
                "DELETE FROM annotations WHERE id = ? AND trajectory_id = ? AND (reviewer = ? OR reviewer LIKE 'agent:%')",
                (annotation_id, trajectory_id, reviewer),
            )
            self._db.commit()
        if cursor.rowcount == 0:
            raise KeyError(annotation_id)

    # -- jev cache --------------------------------------------------------------------

    def get_jev(self, trajectory_id: str, kind: str, version: str, fingerprint: str | None) -> dict[str, Any] | None:
        with self._locked():
            row = self._db.execute(
                "SELECT * FROM jev_results WHERE trajectory_id = ? AND kind = ?",
                (trajectory_id, kind),
            ).fetchone()
        if row is None or row["version"] != version or (fingerprint and row["fingerprint"] != fingerprint):
            return None
        return json.loads(row["result"])

    def put_jev(
        self,
        trajectory_id: str,
        kind: str,
        version: str,
        fingerprint: str | None,
        model: str | None,
        input_tokens: int | None,
        result: dict[str, Any],
    ) -> None:
        with self._locked():
            self._db.execute(
                "INSERT OR REPLACE INTO jev_results VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    trajectory_id,
                    kind,
                    version,
                    fingerprint,
                    model,
                    input_tokens,
                    json.dumps(result, ensure_ascii=False),
                    now(),
                ),
            )
            self._db.commit()

    def jev_usage(self, collection: str | None = None) -> dict[str, Any]:
        """Jev requests stored and their input tokens (all versions), for one collection
        or the whole index."""
        sql = "SELECT COUNT(*), COALESCE(SUM(j.input_tokens), 0) FROM jev_results j"
        params: list[Any] = []
        if collection:
            sql += " JOIN trajectories t ON t.id = j.trajectory_id WHERE t.collection = ?"
            params.append(collection)
        with self._locked():
            row = self._db.execute(sql, params).fetchone()
        return {"results": row[0], "input_tokens": row[1]}

    # -- rewrite review -------------------------------------------------------------------

    def find_runs(self, collection: str, run_ids: Iterable[str] | None = None) -> dict[str, dict[str, Any]]:
        """Index rows of a collection by sample id (`run_id`): all, or the ones asked for."""
        columns = "id, run_id, title, steps, group_key, group_role, segment, path, fingerprint"
        with self._locked():
            if run_ids is None:
                rows = self._db.execute(f"SELECT {columns} FROM trajectories WHERE collection = ?", (collection,)).fetchall()
            else:
                rows = []
                for run_id in run_ids:
                    rows.extend(self._db.execute(f"SELECT {columns} FROM trajectories WHERE collection = ? AND run_id = ?", (collection, run_id)).fetchall())
        return {row["run_id"]: dict(row) for row in rows if row["run_id"]}

    def save_rewrite_batch(self, batch: dict[str, Any], annotations: dict[str, dict[str, Any]]) -> None:
        rows = []
        for sample_id, payload in annotations.items():
            warned = sum(1 for change in payload.get("changes") or [] if change.get("warnings"))
            rows.append((batch["id"], sample_id, payload.get("status"), len(payload.get("changes") or []), warned, json.dumps(payload, ensure_ascii=False)))
        with self._locked():
            if self._db.execute("SELECT 1 FROM rewrite_batches WHERE id = ?", (batch["id"],)).fetchone():
                raise ValueError(f"a rewrite batch named {batch['id']!r} already exists")
            self._db.execute(
                "INSERT INTO rewrite_batches (id, name, original_collection, rewritten_collection, annotations, plan, settings, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    batch["id"], batch["name"], batch["original_collection"], batch["rewritten_collection"],
                    json.dumps(batch.get("annotations"), ensure_ascii=False), json.dumps(batch.get("plan") or {}, ensure_ascii=False),
                    json.dumps(batch.get("settings") or {}, ensure_ascii=False), now(),
                ),
            )
            self._db.executemany(
                "INSERT INTO rewrite_annotations (batch_id, sample_id, status, changes, warned, payload) VALUES (?, ?, ?, ?, ?, ?)", rows
            )
            self._db.commit()

    def _batch(self, row: sqlite3.Row, with_plan: bool) -> dict[str, Any]:
        item = {key: row[key] for key in ("id", "name", "original_collection", "rewritten_collection", "created_at")}
        for key in ("annotations", "settings", *(("plan",) if with_plan else ())):
            item[key] = json.loads(row[key]) if row[key] else None
        return item

    def rewrite_batches(self) -> list[dict[str, Any]]:
        with self._locked():
            rows = self._db.execute(
                "SELECT id, name, original_collection, rewritten_collection, annotations, settings, created_at FROM rewrite_batches ORDER BY created_at DESC"
            ).fetchall()
            verdicts = dict(self._db.execute("SELECT batch_id, COUNT(*) FROM rewrite_verdicts GROUP BY batch_id").fetchall())
        return [{**self._batch(row, with_plan=False), "verdicts": verdicts.get(row["id"], 0)} for row in rows]

    def rewrite_batch(self, batch_id: str) -> dict[str, Any] | None:
        with self._locked():
            row = self._db.execute("SELECT * FROM rewrite_batches WHERE id = ?", (batch_id,)).fetchone()
        return self._batch(row, with_plan=True) if row else None

    def rewrite_annotation(self, batch_id: str, sample_id: str) -> dict[str, Any] | None:
        with self._locked():
            row = self._db.execute(
                "SELECT payload FROM rewrite_annotations WHERE batch_id = ? AND sample_id = ?", (batch_id, sample_id)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def rewrite_annotation_counts(self, batch_id: str) -> dict[str, dict[str, Any]]:
        with self._locked():
            rows = self._db.execute(
                "SELECT sample_id, status, changes, warned FROM rewrite_annotations WHERE batch_id = ?", (batch_id,)
            ).fetchall()
        return {row["sample_id"]: {"status": row["status"], "changes": row["changes"], "warned": row["warned"]} for row in rows}

    def rewrite_verdicts(self, batch_id: str, sample_id: str | None = None, reviewer: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM rewrite_verdicts WHERE batch_id = ?"
        params: list[Any] = [batch_id]
        if sample_id is not None:
            sql += " AND sample_id = ?"
            params.append(sample_id)
        if reviewer is not None:
            sql += " AND reviewer = ?"
            params.append(reviewer)
        with self._locked():
            rows = self._db.execute(sql + " ORDER BY updated_at", params).fetchall()
        return [{**dict(row), "detail": json.loads(row["detail"]) if row["detail"] else None} for row in rows]

    def save_rewrite_verdict(self, batch_id: str, sample_id: str, key: str, reviewer: str, fields: dict[str, Any]) -> dict[str, Any]:
        stamp = now()
        with self._locked():
            self._db.execute(
                "INSERT INTO rewrite_verdicts (batch_id, sample_id, key, reviewer, kind, verdict, error_type, note, detail, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(batch_id, sample_id, key, reviewer) DO UPDATE SET "
                "kind=excluded.kind, verdict=excluded.verdict, error_type=excluded.error_type, note=excluded.note, "
                "detail=excluded.detail, updated_at=excluded.updated_at",
                (
                    batch_id, sample_id, key, reviewer, fields["kind"], fields["verdict"], fields.get("error_type"), fields.get("note"),
                    json.dumps(fields["detail"], ensure_ascii=False) if fields.get("detail") is not None else None, stamp,
                ),
            )
            self._db.commit()
        return {"batch_id": batch_id, "sample_id": sample_id, "key": key, "reviewer": reviewer, **fields, "updated_at": stamp}

    def delete_rewrite_verdict(self, batch_id: str, sample_id: str, key: str, reviewer: str) -> None:
        with self._locked():
            self._db.execute(
                "DELETE FROM rewrite_verdicts WHERE batch_id = ? AND sample_id = ? AND key = ? AND reviewer = ?",
                (batch_id, sample_id, key, reviewer),
            )
            self._db.commit()

    def rewrite_summaries(self, batch_id: str) -> dict[str, tuple[str, dict[str, Any]]]:
        with self._locked():
            rows = self._db.execute("SELECT sample_id, key, payload FROM rewrite_summaries WHERE batch_id = ?", (batch_id,)).fetchall()
        return {row["sample_id"]: (row["key"], json.loads(row["payload"])) for row in rows}

    def put_rewrite_summary(self, batch_id: str, sample_id: str, key: str, payload: dict[str, Any]) -> None:
        with self._locked():
            self._db.execute(
                "INSERT INTO rewrite_summaries (batch_id, sample_id, key, payload) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(batch_id, sample_id) DO UPDATE SET key=excluded.key, payload=excluded.payload",
                (batch_id, sample_id, key, json.dumps(payload, ensure_ascii=False)),
            )
            self._db.commit()

    def set_rewrite_settings(self, batch_id: str, settings: dict[str, Any]) -> None:
        with self._locked():
            self._db.execute("UPDATE rewrite_batches SET settings = ? WHERE id = ?", (json.dumps(settings, ensure_ascii=False), batch_id))
            self._db.commit()
