from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from trajectory_workbench import digest, practice
from trajectory_workbench.registry import DEFAULT_REGISTRY_PATH
from trajectory_workbench.server import create_server
from trajectory_workbench.service import WorkbenchService
from trajectory_workbench.store import DEFAULT_DB_PATH, Store


def _csv_union(values: list[str] | None) -> str | None:
    parts = [part.strip() for item in (values or []) for part in str(item).split(",") if part.strip()]
    return ",".join(dict.fromkeys(parts)) or None


def _compact_list_item(item: dict[str, Any]) -> dict[str, Any]:
    out = {
        "id": item["id"],
        "collection": item.get("collection"),
        "task_id": item.get("task_id"),
        "task_key": item.get("task_key"),
        "rollout_name": practice.rollout_name_of(item),
        "title": item.get("title"),
        "model": item.get("model"),
        "steps": item.get("steps"),
        "tool_calls": item.get("tool_calls"),
        "tool_errors": item.get("tool_errors"),
        "duration_ms": item.get("duration_ms"),
        "tokens": item.get("tokens"),
        "completion_tokens": item.get("completion_tokens"),
        "thinking_ratio": item.get("thinking_ratio"),
        "loop_step_ratio": item.get("loop_step_ratio"),
        "outcome_status": item.get("outcome_status"),
        "failure_kind": item.get("failure_kind"),
        "v4_tier": item.get("v4_tier"),
        "v4_tier_name": item.get("v4_tier_name"),
        "v4_is_top": item.get("v4_is_top"),
        "v4_r": None if item.get("v4_masked") else item.get("v4_r"),
        "v4_masked": item.get("v4_masked"),
        "v4_status": item.get("v4_status"),
        "v4_scorer": item.get("v4_scorer"),
        "flags": item.get("flags") or [],
        "design_behaviour": item.get("design_behaviour"),
    }
    return out


def _format_list_text(total: int, items: list[dict[str, Any]], offset: int) -> str:
    lines = [f"total: {total} (showing {len(items)}, offset {offset})"]
    if not items:
        return "\n".join(lines) + "\n"
    lines.append("id\trollout\ttask\treward\tsteps\tdesign(chg/rnd/lk/blk)\tflags")
    for item in items:
        if item.get("v4_label"):
            if item.get("v4_masked") or item.get("v4_r") is None:
                rw = "masked"
            else:
                star = "*" if item.get("v4_is_top") else ""
                rw = f"T{item.get('v4_tier')}{star} R={float(item['v4_r']):.4f}"
        else:
            rw = str(item.get("outcome_status") or "unknown")
        db = item.get("design_behaviour") if isinstance(item.get("design_behaviour"), dict) else None
        db_txt = (
            f"{db.get('changes', 0)}/{db.get('renders', 0)}/{db.get('looks', 0)}/{db.get('blind_looks', 0)}"
            if db
            else "-"
        )
        flags = ",".join(item.get("flags") or []) or "-"
        lines.append(
            "\t".join([
                item["id"],
                practice.rollout_name_of(item),
                str(item.get("task_id") or item.get("task_key") or "-"),
                rw,
                str(item.get("steps") or 0),
                db_txt,
                flags,
            ])
        )
    return "\n".join(lines) + "\n"


def _format_search_json(raw: dict[str, Any]) -> dict[str, Any]:
    results = []
    for group in raw.get("results") or []:
        traj = group.get("trajectory") or {}
        results.append({
            "id": traj.get("id"),
            "collection": traj.get("collection"),
            "task_id": traj.get("task_id"),
            "rollout_name": practice.rollout_name_of(traj),
            "v4_tier": traj.get("v4_tier"),
            "v4_is_top": traj.get("v4_is_top"),
            "v4_r": None if traj.get("v4_masked") else traj.get("v4_r"),
            "v4_masked": traj.get("v4_masked"),
            "hits": [
                {
                    "step": h.get("step"),
                    "role": h.get("role"),
                    "field": (h.get("snippet") or {}).get("field"),
                    "snippet": (h.get("snippet") or {}).get("text"),
                }
                for h in group.get("hits") or []
            ],
        })
    return {
        "query": raw.get("query"),
        "terms": raw.get("terms"),
        "hits": raw.get("hits"),
        "trajectories": len(results),
        "limited": raw.get("limited"),
        "snippets_for": raw.get("snippets_for"),
        "results": results,
    }


def _format_search_text(payload: dict[str, Any]) -> str:
    lim = " (limit reached; raise --limit)" if payload.get("limited") else ""
    lines = [
        f"query: {payload['query']!r} | hits: {payload['hits']} across {payload['trajectories']} trajectories{lim}"
    ]
    for group in payload["results"]:
        tid = group["id"]
        for hit in group["hits"]:
            snip = hit.get("snippet") or f"[snippet omitted (> {payload['snippets_for']} trajectories); run: show {tid} --steps {hit['step']}]"
            snip_clean = " ".join(str(snip).split())
            lines.append(f"{tid}\tstep {hit['step']}\t{hit.get('role') or '-'}\t{snip_clean}")
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="trajectory-workbench")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help=f"index database (default: {DEFAULT_DB_PATH})")
    parser.add_argument(
        "--registry",
        type=Path,
        default=DEFAULT_REGISTRY_PATH,
        help="legacy JSON registry to migrate once into an empty index",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="start the browser")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8877)
    add = commands.add_parser(
        "import",
        help="index trajectories under a file or directory (Claude Code, Codex, ATIF, TraceLab, chat/SFT JSONL, MoH)",
    )
    add.add_argument("path")
    add.add_argument("--collection", "--label", dest="collection", help="collection name (default: directory name)")
    add.add_argument(
        "--no-text-index",
        action="store_true",
        help="skip the full-text step index (saves roughly 0.3 KB of index per step on very large exports)",
    )
    v4 = commands.add_parser(
        "import-v4-reward",
        help="index slides-v4 rewards (ROOT/work/<task>/reward.json); matched to trajectories by task id + source-path prefix",
    )
    v4.add_argument("root", help="scoring work root containing work/<task>/reward.json")
    v4.add_argument("--label", required=True, help="name for this reward import; re-importing a label replaces it")
    v4.add_argument("--runs-root", required=True, help="source-path prefix of the scored trajectories")
    rl = commands.add_parser(
        "import-rl-run",
        help="index an RL run's rollouts (RUN/episodes/g*_i*_a* or <task>_a*_<hex>) and each rollout's own reward",
    )
    rl.add_argument("run", help="RL run directory containing episodes/")
    rl.add_argument("--collection", required=True, help="collection name; also the label of its rewards")
    rl.add_argument("--steps", help="comma-separated training steps to index, e.g. 9 or 7,8,9 (default: all)")
    rl.add_argument(
        "--gap-seconds",
        type=float,
        default=3600.0,
        help="time gap in seconds between episodes to split step batches for timestamp-batched runs (default: 3600)",
    )
    rl.add_argument(
        "--first-step",
        type=int,
        default=1,
        help="step number assigned to the first batch in timestamp-batched runs (default: 1)",
    )

    lst = commands.add_parser(
        "list",
        help="list collections (no filters) or list filtered trajectories in a compact format",
    )
    lst.add_argument("--collection", help="filter by collection name")
    lst.add_argument("--flag", action="append", help="rule flag key (repeatable or comma-separated; intersection)")
    lst.add_argument(
        "--tier",
        help="v4 reward tier filter: 0..4, top, not_top, masked, any, none",
    )
    lst.add_argument("--check", action="append", help="failed v4 check id (repeatable or comma-separated; intersection)")
    lst.add_argument("--outcome", choices=["pass", "partial", "fail", "error", "unknown"])
    lst.add_argument("--failure-kind", choices=["budget", "infra", "grader", "agent", "other", "any"])
    lst.add_argument("--masked-reason", help="filter masked rewards by primary reason")
    lst.add_argument("--task", help="filter by task_id or task_key")
    lst.add_argument("--search", help="substring match on title, instruction, run_id or task_id")
    lst.add_argument("--r-min", type=float, help="minimum v4 R")
    lst.add_argument("--r-max", type=float, help="maximum v4 R")
    lst.add_argument(
        "--sort",
        default="imported",
        choices=[
            "imported", "steps", "errors", "tokens", "completion_tokens", "duration",
            "thinking_ratio", "title", "v4_r", "v4_r_asc", "v4_tier", "v4_seconds", "task", "episode",
        ],
    )
    lst.add_argument("--limit", type=int, default=200, help="max rows (default 200; 0 for all)")
    lst.add_argument("--offset", type=int, default=0)
    lst.add_argument("--all-members", action="store_true", help="include non-head episode members (default: episodes only)")
    lst.add_argument("--format", choices=["text", "json", "ids"], dest="output_format")
    lst.add_argument("--json", action="store_true", dest="as_json", help="shorthand for --format json")
    lst.add_argument("--ids-only", action="store_true", help="shorthand for --format ids")

    show = commands.add_parser(
        "show",
        help="compact summary of one trajectory (with optional step range expansion)",
    )
    show.add_argument("trajectory_id", help="16-char trajectory id")
    show.add_argument("--steps", help="step range to expand in full, e.g. '10-25' or '3,7-9'")
    show.add_argument(
        "--max-chars",
        type=int,
        default=digest.DEFAULT_MAX_CHARS,
        help=f"maximum output character budget (default: {digest.DEFAULT_MAX_CHARS})",
    )
    show.add_argument("--format", choices=["markdown", "json"], default="markdown", dest="output_format")
    show.add_argument("--json", action="store_true", dest="as_json", help="shorthand for --format json")

    dig = commands.add_parser(
        "digest",
        help="collection-level summary (reward, signals, groups, noteworthy ids) or A vs B comparison",
    )
    dig.add_argument("--collection", required=True, help="collection name A")
    dig.add_argument("--vs", help="optional collection name B for side-by-side comparison")
    dig.add_argument("--shared-only", action="store_true", help="restrict --vs comparison to shared tasks")
    dig.add_argument("--top", type=int, default=5, help="items per noteworthy category and top spread groups (default: 5)")
    dig.add_argument("--format", choices=["markdown", "json"], default="markdown", dest="output_format")
    dig.add_argument("--json", action="store_true", dest="as_json", help="shorthand for --format json")

    srch = commands.add_parser(
        "search",
        help="full-text search over indexed steps in a collection (returns trajectory id, step, snippet)",
    )
    srch.add_argument("query", help="search terms (all terms must match; quotes for phrases; CJK supported)")
    srch.add_argument("--collection", help="scope search to one collection")
    srch.add_argument("--limit", type=int, default=60, help="max step hits (1..200, default: 60)")
    srch.add_argument("--format", choices=["text", "json"], default="text", dest="output_format")
    srch.add_argument("--json", action="store_true", dest="as_json", help="shorthand for --format json")

    ann = commands.add_parser(
        "annotate",
        help="write an agent finding as a step annotation (author recorded as agent:<name>)",
    )
    ann.add_argument("trajectory_id", help="16-char trajectory id")
    ann.add_argument("--step", type=int, required=True, help="1-based step number")
    ann.add_argument("--note", required=True, help="finding text")
    ann.add_argument("--agent", required=True, help="agent name (stored as agent:<name>)")
    ann.add_argument("--label", help="optional taxonomy label key")

    remove = commands.add_parser(
        "remove-collection",
        help="delete a collection from the index (rows, text index, Jev results, notes, reviews); source files are not touched",
    )
    remove.add_argument("collection")
    remove.add_argument("--yes", action="store_true", help="really delete (otherwise only report what would go)")
    analyze = commands.add_parser("analyze", help="run the Jev step scan over trajectories not yet analyzed")
    analyze.add_argument("--collection")
    analyze.add_argument("--limit", type=int, default=100)
    jev_out = commands.add_parser("export-jev", help="write a collection's Jev results as JSONL, one line per trajectory")
    jev_out.add_argument("collection")
    jev_out.add_argument("out", type=Path, help="new .jsonl file")
    jev_out.add_argument("--url-base", default="", help="workbench URL for trajectory links, e.g. http://host:8416")
    batch = commands.add_parser(
        "rewrite-batch",
        help="pair an original and a rewritten collection by sample id for rewrite review (optionally import the rewrite and attach pipeline annotations)",
    )
    batch.add_argument("name", help="batch name (letters, digits, . _ -)")
    batch.add_argument("--original", required=True, help="collection with the original trajectories")
    batch.add_argument("--rewritten", help="collection with the rewritten trajectories (the collection to import into with --rewritten-path)")
    batch.add_argument("--rewritten-path", help="import the rewritten trajectories from this file or directory first")
    batch.add_argument("--annotations", help="pipeline annotations: an annotations .jsonl or a rewrite run directory (read-only)")
    export = commands.add_parser("export-reviews", help="write reviews as JSONL to stdout")
    export.add_argument("--collection")
    data = commands.add_parser("export", help="write matching trajectories as training JSONL plus a data card")
    data.add_argument("out", type=Path, help="new directory to write dialog.jsonl, data_card.json and data_card.md into")
    data.add_argument("--collection")
    data.add_argument("--mode", choices=["raw", "chat"], default="raw", help="raw: copy original lines; chat: convert to OpenAI chat")
    data.add_argument("--outcome", choices=["pass", "partial", "fail", "error", "unknown"])
    data.add_argument("--ready-only", action="store_true", help="only samples without blocking readiness issues")
    data.add_argument("--roles", help="comma-separated: main,segment,subagent (default: all)")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    if args.command == "serve":
        server = create_server(args.host, args.port, args.db, legacy_registry=args.registry)
        print(f"Trajectory Workbench: http://{args.host}:{server.server_port}/")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return

    service = WorkbenchService(Store(args.db), legacy_registry=args.registry)
    try:
        if args.command == "import":
            def progress(done=None, total=None, message=None):
                if message:
                    print(f"\r[{done or 0}] {message[:100]:<100}", end="", file=sys.stderr, flush=True)

            result = service.import_path(str(Path(args.path).expanduser().resolve()), args.collection, progress, index_text=not args.no_text_index)
            print(file=sys.stderr)
        elif args.command == "import-v4-reward":
            result = service.import_v4_reward(str(Path(args.root).expanduser().resolve()), args.label, args.runs_root)
        elif args.command == "import-rl-run":
            def progress(done=None, message=None, **_):
                print(f"\r[{done}] {(message or '')[:80]:<80}", end="", file=sys.stderr, flush=True)

            steps = [int(part) for part in args.steps.split(",") if part.strip()] if args.steps else None
            result = service.import_rl_run(
                str(Path(args.run).expanduser().resolve()),
                args.collection,
                steps,
                progress,
                gap_seconds=args.gap_seconds,
                first_step=args.first_step,
            )
            print(file=sys.stderr)
        elif args.command == "show":
            fmt = "json" if args.as_json else args.output_format
            out = service.trajectory_digest(
                args.trajectory_id,
                steps=args.steps,
                max_chars=args.max_chars,
                fmt=fmt,
            )
            if fmt == "markdown":
                sys.stdout.write(out)
                return
            result = out
        elif args.command == "digest":
            fmt = "json" if args.as_json else args.output_format
            out = service.collection_digest(
                args.collection,
                vs=args.vs,
                shared_only=args.shared_only,
                top=args.top,
                fmt=fmt,
            )
            if fmt == "markdown":
                sys.stdout.write(out)
                return
            result = out
        elif args.command == "search":
            fmt = "json" if args.as_json else args.output_format
            raw = service.search_steps(args.query, args.collection, args.limit)
            payload = _format_search_json(raw)
            if fmt == "text":
                sys.stdout.write(_format_search_text(payload))
                return
            result = payload
        elif args.command == "annotate":
            result = service.save_annotation(
                args.trajectory_id,
                {"step": args.step, "note": args.note, "label": args.label, "agent": args.agent},
            )
        elif args.command == "analyze":
            rows = service.batch_rows(args.collection, args.limit)

            def progress(done=None, message=None, **_):
                print(f"\r[{done}/{len(rows)}] {(message or '')[:80]:<80}", end="", file=sys.stderr, flush=True)

            result = service.run_batch(rows, progress)
            print(file=sys.stderr)
        elif args.command == "export":
            filters = {
                "collection": args.collection,
                "outcome": args.outcome,
                "ready": True if args.ready_only else None,
                "roles": [item for item in (args.roles or "").split(",") if item] or None,
            }
            target = args.out.expanduser().resolve()
            result = service.export({k: v for k, v in filters.items() if v is not None}, target, args.mode)
            result = {key: value for key, value in result.items() if key != "card"} | {"card": str(target / "data_card.md")}
        elif args.command == "remove-collection":
            names = {item["collection"] for item in service.store.collections()}
            if args.collection not in names:
                raise SystemExit(f"no collection named {args.collection!r}; have: {sorted(names)}")
            if not args.yes:
                result = {"would_remove": service.store.collection_contents(args.collection), "hint": "add --yes to delete"}
            else:
                result = {"removed": service.store.remove_collection(args.collection)}
        elif args.command == "export-jev":
            result = service.export_jev(args.collection, args.out, args.url_base)
        elif args.command == "rewrite-batch":
            if not args.rewritten and not args.rewritten_path:
                raise SystemExit("give --rewritten (a collection) or --rewritten-path (to import)")

            def progress(done=None, total=None, message=None):
                if message:
                    print(f"\r[{done or 0}] {message[:100]:<100}", end="", file=sys.stderr, flush=True)

            result = service.create_rewrite_batch(
                args.name, args.original, rewritten=args.rewritten,
                rewritten_path=str(Path(args.rewritten_path).expanduser().resolve()) if args.rewritten_path else None,
                annotations=str(Path(args.annotations).expanduser().resolve()) if args.annotations else None,
                progress=progress,
            )
            print(file=sys.stderr)
        elif args.command == "export-reviews":
            sys.stdout.write(service.export_reviews(args.collection))
            return
        else:
            # `list`: without trajectory filters, preserve collection listing for compatibility.
            has_traj_filter = any([
                args.collection, args.flag, args.tier, args.check, args.outcome,
                args.failure_kind, args.masked_reason, args.task, args.search,
                args.r_min is not None, args.r_max is not None,
                args.output_format, args.as_json, args.ids_only, args.all_members,
            ])
            if not has_traj_filter:
                result = service.list_collections(sources=True)
            else:
                fmt = "ids" if args.ids_only else ("json" if args.as_json else (args.output_format or "text"))
                limit = None if args.limit == 0 else args.limit
                total, rows = service.store.query_trajectories(
                    reviewer=service.reviewer,
                    collection=args.collection or None,
                    flag=_csv_union(args.flag),
                    v4_tier=args.tier or None,
                    v4_check=_csv_union(args.check),
                    outcome=args.outcome or None,
                    failure_kind=args.failure_kind or None,
                    v4_masked_reason=args.masked_reason or None,
                    task_id=args.task or None,
                    search=args.search or None,
                    v4_r_min=args.r_min,
                    v4_r_max=args.r_max,
                    episodes=not args.all_members,
                    sort=args.sort,
                    offset=args.offset,
                    limit=limit,
                )
                if fmt == "ids":
                    sys.stdout.write("".join(row["id"] + "\n" for row in rows))
                    return
                if fmt == "text":
                    sys.stdout.write(_format_list_text(total, rows, args.offset))
                    return
                result = {
                    "total": total,
                    "shown": len(rows),
                    "offset": args.offset,
                    "items": [_compact_list_item(row) for row in rows],
                }
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (KeyError, ValueError, FileNotFoundError) as error:
        raise SystemExit(f"error: {error}") from error


if __name__ == "__main__":
    main()
