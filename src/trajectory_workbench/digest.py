"""Compact Markdown and JSON digests for external coding agents.

Two read-only entry points, fully deterministic (no LLM/Jev calls, no network):
- Single trajectory (`build_trajectory_summary` / `render_trajectory_markdown`):
  header, v4 reward (with `link_checks` step attribution), rule flags, design behaviour,
  one-line-per-step table (base64 / HTML / long text never expanded), final message, and
  optional expanded step range with explicit omission notices everywhere text is cut.
- Collection digest (`build_collection_digest` / `render_collection_digest_markdown`):
  reuses `stats`, `stats_compare`, and `groups` (never reparsing source files), plus
  noteworthy trajectory IDs grouped by diagnostic category for direct `show <id>` drill-down.
"""

from __future__ import annotations

import difflib
import json
import re
from typing import Any

from trajectory_workbench import practice, signals, v4_reward
from trajectory_workbench.adapters.common import split_task
from trajectory_workbench.excerpt import _fence, _line, _prose, _quote
from trajectory_workbench.signals import SHELL_TOOLS, base_name, command_text


DEFAULT_MAX_CHARS = 30_000
DEFAULT_FIELD_LIMIT = 8_000
FINAL_MESSAGE_LIMIT = 8_000
TASK_SUMMARY_LIMIT = 600
CRITIQUE_LIMIT = 600
MAX_EXPANDED_STEPS = 200

EDIT_KEYS = (("old_string", "new_string"), ("old_str", "new_str"))
WRITE_KEYS = ("content", "file_text")
PATH_KEYS = ("file_path", "path", "notebook_path", "filename", "target_file")

DATA_URI_BASE64_RE = re.compile(
    r"data:(?P<mime>[a-zA-Z0-9/+.-]+);base64,(?P<data>[A-Za-z0-9+/=\s]{64,})"
)
BARE_BASE64_RE = re.compile(
    r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{512,}={0,2}(?![A-Za-z0-9+/=])"
)
HTML_DOC_RE = re.compile(r"^\s*(?:<!doctype\s+html|<html\b|<svg\b)", re.IGNORECASE)
STEP_TOKEN_RE = re.compile(r"(\d+)(?:-(\d+))?")
LOOP_FLAG_KEYS = ("thinking_loop", "near_duplicate_loop", "failed_edit_streak", "loop")


# -- formatting & sanitization ------------------------------------------------------------


def strip_base64(text: str) -> tuple[str, int]:
    """Remove inline data-URI and long bare base64 payloads, returning (cleaned, omitted_chars)."""
    if not text:
        return "", 0
    omitted = 0

    def _replace_uri(match: re.Match[str]) -> str:
        nonlocal omitted
        n = len(match.group("data"))
        omitted += n
        return f"[base64 {match.group('mime')} omitted, {n:,} chars]"

    def _replace_bare(match: re.Match[str]) -> str:
        nonlocal omitted
        n = len(match.group(0))
        omitted += n
        return f"[base64 omitted, {n:,} chars]"

    cleaned = DATA_URI_BASE64_RE.sub(_replace_uri, text)
    if len(cleaned) >= 512:
        cleaned = BARE_BASE64_RE.sub(_replace_bare, cleaned)
    return cleaned, omitted


def parse_step_spec(spec: str, last: int) -> tuple[list[int], bool]:
    """Parse a step range like '3-9, 15' against 1..last.

    Returns `(sorted_steps, was_clamped)`. Raises `ValueError` on bad syntax, when
    completely outside `1..last`, or when more than `MAX_EXPANDED_STEPS` steps are asked.
    """
    if not spec or not spec.strip():
        raise ValueError("step range must not be empty")
    if last <= 0:
        raise ValueError(f"trajectory has no steps; cannot select {spec!r}")
    steps: set[int] = set()
    clamped = False
    for part in re.split(r"[,\s]+", spec.strip()):
        if not part:
            continue
        match = STEP_TOKEN_RE.fullmatch(part)
        if not match:
            raise ValueError(f"cannot parse step range: {part!r} (expected e.g. '10-25' or '3,7-9')")
        start = int(match.group(1))
        end = int(match.group(2) or start)
        if end < start:
            start, end = end, start
        if start < 1 or end > last:
            clamped = True
        lo = max(1, start)
        hi = min(last, end)
        if lo <= hi:
            steps.update(range(lo, hi + 1))
        if len(steps) > MAX_EXPANDED_STEPS:
            raise ValueError(f"step range selects more than {MAX_EXPANDED_STEPS} steps; narrow --steps")
    if not steps:
        raise ValueError(f"step range {spec!r} is outside 1..{last}")
    return sorted(steps), clamped


def format_duration(ms: Any) -> str:
    if not isinstance(ms, (int, float)) or isinstance(ms, bool):
        return "—"
    seconds = max(0, int(round(ms / 1000.0)))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h{minutes:02d}m{secs:02d}s"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def format_ranges(steps: list[int], limit: int = 30) -> str:
    values = sorted({int(s) for s in steps if isinstance(s, int)})
    if not values:
        return ""
    parts: list[str] = []
    start = prev = None
    for val in values[:limit]:
        if start is None:
            start = prev = val
        elif val == prev + 1:
            prev = val
        else:
            parts.append(str(start) if start == prev else f"{start}-{prev}")
            start = prev = val
    if start is not None:
        parts.append(str(start) if start == prev else f"{start}-{prev}")
    more = len(values) - limit
    return ", ".join(parts) + (f" (+{more} more)" if more > 0 else "")


def format_pct(value: float | None, digits: int = 1) -> str:
    if value is None:
        return "—"
    return f"{value * 100:.{digits}f}%"


def format_int(value: Any) -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return "—"
    return f"{int(round(value)):,}"


def format_r(value: Any, digits: int = 4) -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return "—"
    return f"{float(value):.{digits}f}"


def _cell(value: Any, limit: int = 120) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        text = text[: max(1, limit - 1)].rstrip() + "…"
    return text.replace("|", "\\|") or "—"


def _clip_with_notice(text: str, limit: int, *, hint: str) -> tuple[str, int]:
    """Clip text to `limit` keeping head and tail, returning `(rendered, omitted_chars)`."""
    if len(text) <= limit:
        return text, 0
    head = max(1, limit * 2 // 3)
    tail = max(0, limit - head)
    omitted = len(text) - head - tail
    body = text[:head].rstrip("\n")
    marker = f"\n… [省略 {omitted:,} 字符；{hint}] …\n"
    if tail:
        return body + marker + text[-tail:].lstrip("\n"), omitted
    return body + marker, omitted


def _short_path(path: str, max_len: int = 48) -> str:
    cleaned = path.strip()
    if len(cleaned) <= max_len:
        return cleaned
    parts = cleaned.split("/")
    if len(parts) >= 3:
        tail = "/".join(parts[-2:])
        if len(tail) + 2 <= max_len:
            return "…/" + tail
    return "…" + cleaned[-(max_len - 1) :]


def _first_meaningful_line(text: str, limit: int = 72) -> str:
    cleaned, _ = strip_base64(text)
    if HTML_DOC_RE.match(cleaned):
        return f"[HTML {len(text):,} chars]"
    for raw in cleaned.splitlines():
        line = " ".join(raw.split())
        if line:
            if len(line) > limit:
                return line[: limit - 1] + "…"
            return line
    return ""


def _path_of(value: dict[str, Any]) -> str | None:
    for key in PATH_KEYS:
        v = value.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def _summarize_tool_call(tool: dict[str, Any]) -> str:
    name = str(tool.get("name") or "?")
    base = base_name(name)
    inp = tool.get("input")
    if base in SHELL_TOOLS and command_text(tool):
        cmd = command_text(tool)
        first = _first_meaningful_line(cmd, limit=64)
        extra = f" (+{len(cmd) - len(first):,}c)" if len(cmd) > len(first) + 40 else ""
        return f"{name}(`{first}`{extra})"
    if isinstance(inp, dict):
        path = _path_of(inp)
        if path:
            short = _short_path(path)
            for key in WRITE_KEYS:
                if isinstance(inp.get(key), str):
                    val = inp[key]
                    kind = "HTML " if HTML_DOC_RE.match(val) else ""
                    return f"{name}({short}, {kind}{len(val):,}c)"
            for old_k, new_k in EDIT_KEYS:
                if isinstance(inp.get(old_k), str) and isinstance(inp.get(new_k), str):
                    return f"{name}({short}, -{len(inp[old_k])}c/+{len(inp[new_k])}c)"
            if isinstance(inp.get("edits"), list):
                return f"{name}({short}, {len(inp['edits'])} edits)"
            return f"{name}({short})"
        patch = inp.get("patch") or inp.get("input")
        if base == "apply_patch" and isinstance(patch, str):
            files = re.findall(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", patch, re.MULTILINE)
            shown = ", ".join(_short_path(f, 32) for f in files[:3])
            more = f" +{len(files) - 3}" if len(files) > 3 else ""
            return f"{name}({shown}{more})" if files else f"{name}({len(patch):,}c)"
        # Compact key=value summary of short scalar fields
        bits: list[str] = []
        for k, v in list(inp.items())[:3]:
            if isinstance(v, str):
                cleaned, _ = strip_base64(v)
                if HTML_DOC_RE.match(cleaned):
                    bits.append(f"{k}=[HTML {len(v):,}c]")
                elif len(cleaned) > 40:
                    bits.append(f"{k}=[{len(v):,}c]")
                else:
                    bits.append(f"{k}={_first_meaningful_line(cleaned, 36)}")
            elif isinstance(v, (int, float, bool)):
                bits.append(f"{k}={v}")
            elif isinstance(v, list):
                bits.append(f"{k}=[{len(v)} items]")
            elif isinstance(v, dict):
                bits.append(f"{k}={{...}}")
        suffix = f", +{len(inp) - 3}" if len(inp) > 3 else ""
        return f"{name}({', '.join(bits)}{suffix})" if bits else f"{name}()"
    if isinstance(inp, str):
        if base == "apply_patch":
            files = re.findall(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", inp, re.MULTILINE)
            if files:
                shown = ", ".join(_short_path(f, 32) for f in files[:3])
                return f"{name}({shown})"
        first = _first_meaningful_line(inp, limit=50)
        return f"{name}({first})" if first else f"{name}({len(inp):,}c)"
    return f"{name}()"


def _summarize_tool_result(tool: dict[str, Any], *, is_blind_look: bool = False) -> tuple[str, bool, int]:
    result = tool.get("result")
    if result is None:
        return "no result", False, 0
    is_err = bool(result.get("is_error"))
    images = len(result.get("images") or [])
    text = result.get("text") or ""
    img_tag = f" [+{images} img{' blind' if is_blind_look else ''}]" if images else ""
    if is_err:
        first = _first_meaningful_line(text, limit=64)
        inf = " (inferred)" if result.get("error_inferred") else ""
        return f"ERR{inf}: {first or '(empty)'}{img_tag}", True, images
    cleaned, omitted_b64 = strip_base64(text)
    if not text:
        return ("ok" + img_tag) if img_tag else "ok (empty)", False, images
    if HTML_DOC_RE.match(cleaned):
        return f"ok ([HTML {len(text):,}c]){img_tag}", False, images
    if omitted_b64:
        return f"ok ({len(text):,}c, base64 stripped){img_tag}", False, images
    if len(cleaned) <= 56 and "\n" not in cleaned.strip():
        return f"ok: {_first_meaningful_line(cleaned, 56)}{img_tag}", False, images
    first = _first_meaningful_line(cleaned, limit=44)
    return f"ok ({len(text):,}c: {first}){img_tag}", False, images


def _render_tool_input_expanded(tool: dict[str, Any]) -> tuple[str, str, str]:
    """Return `(label, fence_lang, raw_body)` for an expanded tool call."""
    value = tool.get("input")
    name = base_name(tool.get("name") or "")
    if name in SHELL_TOOLS and command_text(tool):
        return "", "sh", command_text(tool)
    if isinstance(value, dict):
        path = _path_of(value)
        label = f"`{_line(path)}`" if path else ""
        for old_key, new_key in EDIT_KEYS:
            if isinstance(value.get(old_key), str) and isinstance(value.get(new_key), str):
                diff_lines = list(
                    difflib.unified_diff(
                        value[old_key].splitlines(), value[new_key].splitlines(), lineterm="", n=1
                    )
                )
                return label, "diff", "\n".join(diff_lines[2:]) if diff_lines else "(no change)"
        edits = value.get("edits")
        if isinstance(edits, list) and edits and all(isinstance(item, dict) for item in edits):
            pieces: list[str] = []
            for idx, item in enumerate(edits, start=1):
                old = next((item[k] for k, _ in EDIT_KEYS if isinstance(item.get(k), str)), "")
                new = next((item[k] for _, k in EDIT_KEYS if isinstance(item.get(k), str)), "")
                diff_lines = list(difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=1))
                pieces.append(f"@@ edit {idx}/{len(edits)}\n" + ("\n".join(diff_lines[2:]) if diff_lines else "(no change)"))
            return label, "diff", "\n".join(pieces)
        written = next((value[key] for key in WRITE_KEYS if isinstance(value.get(key), str)), None)
        if written is not None and path:
            lines_n = written.count("\n") + 1
            return f"{label} ({lines_n:,} lines, {len(written):,} chars)", "", written
        patch = value.get("patch") or value.get("input")
        if name == "apply_patch" and isinstance(patch, str):
            return label, "diff", patch
        return label, "json", json.dumps(value, ensure_ascii=False, indent=2, default=str)
    if isinstance(value, str):
        return "", "diff" if name == "apply_patch" else "", value
    return "", "json", json.dumps(value, ensure_ascii=False, indent=2, default=str)


def _image_refs(images: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    for img in images or []:
        if not isinstance(img, dict):
            continue
        entry: dict[str, Any] = {}
        if img.get("url"):
            entry["url"] = img["url"]
        elif img.get("path"):
            entry["path"] = img["path"]
        if img.get("media_type"):
            entry["media_type"] = img["media_type"]
        if isinstance(img.get("data"), str):
            entry["base64_chars"] = len(img["data"])
        refs.append(entry)
    return refs


# -- single trajectory summary ------------------------------------------------------------


def _design_from_artifacts(
    row: dict[str, Any],
    artifacts_payload: dict[str, Any] | None,
    sandbox_slides_task: bool,
) -> dict[str, Any]:
    beh = dict((artifacts_payload or {}).get("behaviour") or row.get("design_behaviour") or {})
    events = (artifacts_payload or {}).get("events") or []
    changes_idx = [i for i, e in enumerate(events) if e.get("kind") == "change"]
    renders_idx = [i for i, e in enumerate(events) if e.get("kind") == "render"]
    renders_ok_idx = [i for i in renders_idx if not events[i].get("failed")]
    looks_idx = [i for i, e in enumerate(events) if e.get("kind") == "look"]
    blind_idx = [i for i, e in enumerate(events) if e.get("kind") == "blind_look"]

    last_change_idx = changes_idx[-1] if changes_idx else None
    last_render_idx = renders_idx[-1] if renders_idx else None
    last_render_ok_idx = renders_ok_idx[-1] if renders_ok_idx else None
    last_look_idx = looks_idx[-1] if looks_idx else None
    last_blind_idx = blind_idx[-1] if blind_idx else None

    last_change_step = events[last_change_idx]["step"] if last_change_idx is not None else beh.get("last_change_step")
    last_render_step = events[last_render_idx]["step"] if last_render_idx is not None else beh.get("last_render_step")
    last_render_failed = bool(events[last_render_idx].get("failed")) if last_render_idx is not None else False
    last_look_step = events[last_look_idx]["step"] if last_look_idx is not None else beh.get("last_look_step")
    last_blind_look_step = events[last_blind_idx]["step"] if last_blind_idx is not None else beh.get("last_blind_look_step")

    if events:
        rendered_after_last_change: bool | None = bool(
            last_render_idx is not None and last_change_idx is not None and last_render_idx > last_change_idx
        )
        rendered_ok_after_last_change: bool | None = bool(
            last_render_ok_idx is not None and last_change_idx is not None and last_render_ok_idx > last_change_idx
        )
        looked_after_last_change = bool(
            last_look_idx is not None and last_change_idx is not None and last_look_idx > last_change_idx
        )
        blind_looked_after_last_change: bool | None = bool(
            last_blind_idx is not None and last_change_idx is not None and last_blind_idx > last_change_idx
        )
    else:
        rendered_after_last_change = beh.get("rendered_after_last_change")
        rendered_ok_after_last_change = rendered_after_last_change
        looked_after_last_change = bool(beh.get("looked_after_last_change"))
        blind_looked_after_last_change = beh.get("blind_looked_after_last_change")

    n_changes = int(beh.get("changes") or 0)
    n_renders = int(beh.get("renders") or 0)
    n_renders_failed = sum(1 for i in renders_idx if events[i].get("failed"))
    n_looks = int(beh.get("looks") or 0)
    n_blind = int(beh.get("blind_looks") or 0)
    applicable = bool(sandbox_slides_task or n_changes or n_renders or n_looks or n_blind)

    return {
        "applicable": applicable,
        "changes": n_changes,
        "change_steps": int(beh.get("change_steps") or 0),
        "renders": n_renders,
        "renders_failed": n_renders_failed,
        "looks": n_looks,
        "blind_looks": n_blind,
        "total_looks": int(beh.get("total_looks") or (n_looks + n_blind)),
        "cycles": int(beh.get("cycles") or 0),
        "first_look_step": beh.get("first_look_step"),
        "last_change_step": last_change_step,
        "last_render_step": last_render_step,
        "last_render_failed": last_render_failed,
        "last_look_step": last_look_step,
        "last_blind_look_step": last_blind_look_step,
        "changes_after_last_look": int(beh.get("changes_after_last_look") or 0),
        "looked_after_last_change": looked_after_last_change,
        "rendered_after_last_change": rendered_after_last_change,
        "rendered_ok_after_last_change": rendered_ok_after_last_change,
        "blind_looked_after_last_change": blind_looked_after_last_change,
    }


def _reward_section(
    reward: dict[str, Any] | None,
    check_links: list[dict[str, Any]] | None,
) -> dict[str, Any] | None:
    if not reward:
        return None
    masked = v4_reward.is_masked(reward)
    is_top = v4_reward.is_top_tier(reward)
    max_tier = v4_reward.top_tier_for_scorer(reward.get("scorer"))
    links_by_index = {int(c["index"]): c for c in (check_links or []) if isinstance(c, dict) and "index" in c}
    failed_out: list[dict[str, Any]] = []
    for idx, item in enumerate(reward.get("failed") or []):
        if not isinstance(item, dict):
            continue
        evidence = item.get("evidence")
        note = evidence.get("note") if isinstance(evidence, dict) else evidence if isinstance(evidence, str) else None
        viewport = evidence.get("viewport") if isinstance(evidence, dict) else None
        link = links_by_index.get(idx) or {}
        entry: dict[str, Any] = {
            "id": item.get("id"),
            "layer": item.get("layer"),
            "severity": item.get("severity"),
            "viewport": viewport,
            "slides": [s for s in (item.get("slides") or []) if isinstance(s, int)],
            "note": str(note)[:240] if note else None,
            "seen": link.get("seen", "untraceable"),
            "last_edit_step": link.get("last_edit_step"),
            "last_edit_via": link.get("last_edit_via"),
            "introduced_step": link.get("introduced_step"),
            "looks_after": link.get("looks_after"),
            "look_steps": link.get("look_steps") or [],
            "slide_look_steps": link.get("slide_look_steps") or [],
        }
        failed_out.append(entry)
    derived_out: list[dict[str, Any]] = []
    for item in reward.get("derived_items") or []:
        if not isinstance(item, dict):
            continue
        evidence = item.get("evidence")
        note = evidence.get("note") if isinstance(evidence, dict) else evidence if isinstance(evidence, str) else None
        derived_out.append({
            "id": item.get("id"),
            "layer": item.get("layer"),
            "severity": item.get("severity"),
            "slides": [s for s in (item.get("slides") or []) if isinstance(s, int)],
            "note": str(note)[:240] if note else None,
        })
    subscores = {
        k: reward.get(k)
        for k in ("a_L3", "m", "p", "q", "n_minor", "n_l2_normal")
        if reward.get(k) is not None
    }
    timing = reward.get("timing") if isinstance(reward.get("timing"), dict) else {}
    critique = reward.get("critique") if isinstance(reward.get("critique"), str) else None
    return {
        "label": reward.get("label"),
        "scorer": reward.get("scorer"),
        "max_tier": max_tier,
        "tier": reward.get("tier"),
        "tier_name": reward.get("tier_name"),
        "is_top": is_top,
        "R": None if masked else reward.get("R"),
        "masked": masked,
        "masked_reason": v4_reward.masked_reason(reward) if masked else None,
        "failed_stage": reward.get("failed_stage"),
        "deck_fault": reward.get("deck_fault"),
        "unknown": reward.get("unknown"),
        "timing": {k: timing.get(k) for k in ("retried", "L3_dropped") if timing.get(k)},
        "subscores": subscores,
        "failed_checks": failed_out,
        "derived_items": derived_out,
        "critique": critique[:CRITIQUE_LIMIT] if critique else None,
        "critique_total_chars": len(critique) if critique else 0,
    }


def build_trajectory_summary(
    row: dict[str, Any],
    run: Any,
    *,
    reward: dict[str, Any] | None = None,
    artifacts_payload: dict[str, Any] | None = None,
    annotations: list[dict[str, Any]] | None = None,
    review: dict[str, Any] | None = None,
    messages: list[dict[str, Any]] | None = None,
    steps_spec: str | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> dict[str, Any]:
    """Build the structured summary (and optional expanded steps) for one trajectory."""
    trajectory_id = row["id"]
    msgs = messages if messages is not None else run.messages
    total_steps = len(msgs)
    max_chars = max(2_000, int(max_chars))

    chosen_steps: list[int] | None = None
    steps_clamped = False
    if steps_spec is not None and str(steps_spec).strip():
        chosen_steps, steps_clamped = parse_step_spec(str(steps_spec), total_steps)

    # Task summary
    raw_instruction = (run.task or {}).get("instruction") or row.get("instruction") or ""
    request_text, wrapper_text = split_task(raw_instruction) if raw_instruction else ("", "")
    request_clean, _ = strip_base64(request_text)
    task_summary = request_clean[:TASK_SUMMARY_LIMIT]
    task_truncated = max(0, len(request_clean) - len(task_summary))

    # Signals
    sig_blob = row.get("signals") if isinstance(row.get("signals"), dict) else {}
    sig_values = sig_blob.get("values") if isinstance(sig_blob.get("values"), dict) else {}
    sandbox_slides_task = bool(sig_values.get("sandbox_slides_task"))
    flags_list = [
        {
            "key": f.get("key"),
            "label": f.get("label") or signals.FLAG_LABELS.get(f.get("key") or "", f.get("key")),
            "severity": f.get("severity") or signals.FLAG_SEVERITY.get(f.get("key") or "", "info"),
            "steps": list(f.get("steps") or []),
            "detail": f.get("detail") or "",
        }
        for f in (sig_blob.get("flags") or [])
        if isinstance(f, dict)
    ]
    flags_by_step: dict[int, list[str]] = {}
    for flag in flags_list:
        for st in flag["steps"]:
            if isinstance(st, int):
                flags_by_step.setdefault(st, []).append(str(flag["key"]))

    # Design behaviour & blind look call ids
    design = _design_from_artifacts(row, artifacts_payload, sandbox_slides_task)
    blind_tool_ids = {
        e.get("tool_id")
        for e in ((artifacts_payload or {}).get("events") or [])
        if e.get("kind") == "blind_look" and e.get("tool_id")
    }

    # Annotations
    notes_list = [
        {
            "id": a.get("id"),
            "step": a.get("step"),
            "reviewer": a.get("reviewer"),
            "is_agent": str(a.get("reviewer") or "").startswith("agent:"),
            "label": a.get("label"),
            "note": a.get("note") or "",
            "created_at": a.get("created_at"),
        }
        for a in (annotations or [])
    ]
    notes_by_step: dict[int, list[dict[str, Any]]] = {}
    for a in notes_list:
        if isinstance(a.get("step"), int):
            notes_by_step.setdefault(a["step"], []).append(a)

    # Step table (one row per step; base64 / HTML / long text never expanded)
    steps_table: list[dict[str, Any]] = []
    total_thinking_chars = 0
    total_tool_io_chars = 0
    for msg in msgs:
        step_no = msg["step"]
        thinking = msg.get("thinking") or ""
        text = msg.get("text") or ""
        total_thinking_chars += len(thinking)
        tools = msg.get("tools") or []
        tool_summaries: list[str] = []
        res_summaries: list[str] = []
        any_err = False
        img_count = len(msg.get("images") or [])
        for tool in tools:
            inp = tool.get("input")
            inp_len = len(inp) if isinstance(inp, str) else len(json.dumps(inp, ensure_ascii=False, default=str))
            res_text = (tool.get("result") or {}).get("text") or ""
            total_tool_io_chars += inp_len + len(res_text)
            tool_summaries.append(_summarize_tool_call(tool))
            r_sum, is_err, r_imgs = _summarize_tool_result(
                tool, is_blind_look=tool.get("id") in blind_tool_ids
            )
            res_summaries.append(r_sum)
            any_err = any_err or is_err
            img_count += r_imgs
        if len(tool_summaries) > 3:
            tools_line = "; ".join(tool_summaries[:3]) + f" (+{len(tool_summaries) - 3} more)"
            res_line = "; ".join(res_summaries[:3]) + f" (+{len(res_summaries) - 3} more)"
        else:
            tools_line = "; ".join(tool_summaries) if tool_summaries else "—"
            res_line = "; ".join(res_summaries) if res_summaries else (
                f"[+{img_count} img]" if img_count else "—"
            )
        steps_table.append({
            "step": step_no,
            "role": msg.get("role") or "?",
            "layer": msg.get("layer"),
            "compaction": bool(msg.get("compaction")),
            "tools_summary": tools_line,
            "result_summary": res_line,
            "has_error": any_err,
            "images": img_count,
            "thinking_chars": len(thinking),
            "text_chars": len(text),
        })

    # Final assistant message
    final_msg_obj: dict[str, Any] | None = None
    last_assistant_text = next(
        (m for m in reversed(msgs) if m.get("role") == "assistant" and (m.get("text") or "").strip()),
        None,
    )
    if last_assistant_text is None:
        last_assistant_text = next((m for m in reversed(msgs) if m.get("role") == "assistant"), None)
    if last_assistant_text is not None:
        raw_final = last_assistant_text.get("text") or ""
        cleaned_final, b64_omitted = strip_base64(raw_final)
        cap = min(FINAL_MESSAGE_LIMIT, max(2_000, max_chars // 3))
        final_step = last_assistant_text["step"]
        clipped_final, cut_chars = _clip_with_notice(
            cleaned_final,
            cap,
            hint=f"查看完整最终消息: show {trajectory_id} --steps {final_step} --max-chars {len(cleaned_final) + 4000}",
        )
        final_msg_obj = {
            "step": final_step,
            "role": last_assistant_text.get("role"),
            "is_last_step": final_step == (msgs[-1]["step"] if msgs else None),
            "total_chars": len(raw_final),
            "base64_omitted_chars": b64_omitted,
            "truncated_chars": cut_chars,
            "text": clipped_final,
        }

    # Expanded steps (when --steps / ?steps= is requested)
    expanded_steps: list[dict[str, Any]] | None = None
    field_limit = DEFAULT_FIELD_LIMIT
    if chosen_steps is not None:
        wanted = set(chosen_steps)
        # Scale per-field limit so expanded steps fit comfortably inside max_chars
        budget_for_steps = max(3_000, max_chars - 2_500)
        field_limit = max(600, min(DEFAULT_FIELD_LIMIT, budget_for_steps // max(1, len(chosen_steps) * 2)))
        expanded_steps = []
        for msg in msgs:
            step_no = msg["step"]
            if step_no not in wanted:
                continue
            hint = f"提高上限: show {trajectory_id} --steps {step_no} --max-chars {max_chars * 2}"
            thinking_raw = msg.get("thinking") or ""
            thinking_clean, thinking_b64 = strip_base64(thinking_raw)
            thinking_text, thinking_cut = _clip_with_notice(thinking_clean, field_limit, hint=hint)

            body_raw = msg.get("text") or ""
            body_clean, body_b64 = strip_base64(body_raw)
            body_text, body_cut = _clip_with_notice(body_clean, field_limit, hint=hint)

            expanded_tools: list[dict[str, Any]] = []
            for tool in msg.get("tools") or []:
                label, lang, raw_in = _render_tool_input_expanded(tool)
                in_clean, in_b64 = strip_base64(raw_in)
                in_text, in_cut = _clip_with_notice(in_clean, field_limit, hint=hint)

                res = tool.get("result")
                if res is not None:
                    res_raw = res.get("text") or ""
                    res_clean, res_b64 = strip_base64(res_raw)
                    res_text, res_cut = _clip_with_notice(res_clean, field_limit, hint=hint)
                    res_out: dict[str, Any] | None = {
                        "is_error": bool(res.get("is_error")),
                        "error_inferred": bool(res.get("error_inferred")),
                        "total_chars": len(res_raw),
                        "base64_omitted_chars": res_b64,
                        "truncated_chars": res_cut,
                        "text": res_text,
                        "images": _image_refs(res.get("images")),
                        "blind_look": tool.get("id") in blind_tool_ids,
                    }
                else:
                    res_out = None
                expanded_tools.append({
                    "name": tool.get("name"),
                    "layer": tool.get("layer"),
                    "input_label": label,
                    "input_lang": lang,
                    "input_total_chars": len(raw_in),
                    "input_base64_omitted_chars": in_b64,
                    "input_truncated_chars": in_cut,
                    "input_text": in_text,
                    "result": res_out,
                })
            expanded_steps.append({
                "step": step_no,
                "role": msg.get("role"),
                "layer": msg.get("layer"),
                "offset_ms": msg.get("offset_ms"),
                "compaction": bool(msg.get("compaction")),
                "flags": flags_by_step.get(step_no) or [],
                "annotations": notes_by_step.get(step_no) or [],
                "thinking_total_chars": len(thinking_raw),
                "thinking_base64_omitted_chars": thinking_b64,
                "thinking_truncated_chars": thinking_cut,
                "thinking": thinking_text,
                "text_total_chars": len(body_raw),
                "text_base64_omitted_chars": body_b64,
                "text_truncated_chars": body_cut,
                "text": body_text,
                "images": _image_refs(msg.get("images")),
                "tools": expanded_tools,
            })

    outcome_raw = run.outcome or {}
    outcome = {
        "status": outcome_raw.get("status") or row.get("outcome_status") or "unknown",
        "score": outcome_raw.get("score") if outcome_raw.get("score") is not None else row.get("outcome_score"),
        "reason": outcome_raw.get("reason") or row.get("outcome_reason"),
        "failure_kind": row.get("failure_kind"),
        "infra_failure": bool(outcome_raw.get("infra_failure") or row.get("infra_failure")),
    }
    meta = run.meta or {}
    return {
        "id": trajectory_id,
        "task_id": row.get("task_id"),
        "task_key": row.get("task_key"),
        "title": row.get("title") or run.title or trajectory_id,
        "task_summary": task_summary,
        "task_total_chars": len(request_clean),
        "task_truncated_chars": task_truncated,
        "task_has_harness_wrapper": bool(wrapper_text),
        "task_wrapper_chars": len(wrapper_text),
        "collection": row.get("collection"),
        "rollout_name": practice.rollout_name_of(row, reward),
        "model": row.get("model") or meta.get("model"),
        "harness": row.get("harness") or meta.get("harness") or run.adapter_id,
        "adapter_id": run.adapter_id,
        "source_path": row.get("path") or run.source_path,
        "metrics": {
            "steps": total_steps,
            "tool_calls": row.get("tool_calls") if row.get("tool_calls") is not None else len(run.tools),
            "tool_errors": row.get("tool_errors") or 0,
            "duration_ms": row.get("duration_ms"),
            "tokens": row.get("tokens"),
            "completion_tokens": row.get("completion_tokens"),
            "context_peak": row.get("context_peak"),
            "max_turn_output_tokens": row.get("max_turn_output_tokens"),
            "thinking_ratio": row.get("thinking_ratio"),
            "loop_step_ratio": row.get("loop_step_ratio"),
        },
        "outcome": outcome,
        "v4_reward": _reward_section(reward, (artifacts_payload or {}).get("checks")),
        "signals": {
            "sandbox_slides_task": sandbox_slides_task,
            "flags": flags_list,
        },
        "design_behaviour": design,
        "annotations": notes_list,
        "review": {
            "human_status": review.get("human_status"),
            "labels": review.get("labels") or [],
            "turning_step": review.get("turning_step"),
            "turning_note": review.get("turning_note"),
            "hypothesis": review.get("hypothesis"),
        } if review else None,
        "steps_table": steps_table,
        "final_message": final_msg_obj,
        "expanded_steps": expanded_steps,
        "requested_steps": chosen_steps,
        "requested_steps_clamped": steps_clamped,
        "omissions": {
            "thinking_chars_folded": 0 if expanded_steps is not None else total_thinking_chars,
            "tool_io_chars_folded": 0 if expanded_steps is not None else total_tool_io_chars,
            "field_limit": field_limit if expanded_steps is not None else None,
            "max_chars": max_chars,
            "drill_down_cli": f"trajectory-workbench show {trajectory_id} --steps A-B",
            "drill_down_http": f"GET /api/trajectories/{trajectory_id}/digest.md?steps=A-B",
        },
    }


def _seen_label(check: dict[str, Any]) -> str:
    seen = check.get("seen")
    if seen == "untraceable" or check.get("last_edit_step") is None:
        return "未定位到步骤"
    step = check["last_edit_step"]
    via = check.get("last_edit_via") or "text"
    if seen == "slide":
        looks = format_ranges(check.get("slide_look_steps") or [])
        return f"最后改动步 {step} ({via}) · 之后看过该页图 (步 {looks})"
    if seen == "other":
        looks = format_ranges(check.get("look_steps") or [])
        return f"最后改动步 {step} ({via}) · 之后看过其他图 (步 {looks})"
    return f"最后改动步 {step} ({via}) · 之后未看图"


def render_trajectory_markdown(data: dict[str, Any]) -> str:
    """Render `build_trajectory_summary()` output as compact Markdown respecting `max_chars`."""
    tid = data["id"]
    metrics = data["metrics"]
    max_chars = int((data.get("omissions") or {}).get("max_chars") or DEFAULT_MAX_CHARS)
    expanded = data.get("expanded_steps")

    lines: list[str] = [f"# {_line(data.get('title') or tid)}", ""]
    lines.append(
        " · ".join([
            f"id `{tid}`",
            f"集合 `{_line(data.get('collection'))}`",
            f"题目 `{_line(data.get('task_id') or data.get('task_key') or '—')}`",
            f"rollout `{_line(data.get('rollout_name') or '—')}`",
            f"模型 `{_line(data.get('model') or '?')}`",
        ])
    )
    lines.append(
        " · ".join([
            f"步数 **{metrics['steps']}**",
            f"工具调用 {metrics['tool_calls']}（报错 {metrics['tool_errors']}）",
            f"时长 {format_duration(metrics.get('duration_ms'))}",
            f"总 token {format_int(metrics.get('tokens'))}",
            f"生成 token {format_int(metrics.get('completion_tokens'))}",
            f"思考占比 {format_pct(metrics.get('thinking_ratio'))}",
        ])
    )
    extra_metrics = []
    if metrics.get("context_peak") is not None:
        extra_metrics.append(f"上下文峰值 {format_int(metrics['context_peak'])}")
    if metrics.get("max_turn_output_tokens") is not None:
        extra_metrics.append(f"单轮最大输出 {format_int(metrics['max_turn_output_tokens'])}")
    if metrics.get("loop_step_ratio") is not None:
        extra_metrics.append(f"打转步占比 {format_pct(metrics['loop_step_ratio'])}")
    if extra_metrics:
        lines.append(" · ".join(extra_metrics))
    if data.get("task_summary"):
        lines += ["", "## 题面摘要", "", _quote(data["task_summary"])]
        if data.get("task_truncated_chars"):
            lines.append(
                f"*(题面省略 {data['task_truncated_chars']:,} 字，总计 {data['task_total_chars']:,} 字；"
                f"使用 `trajectory-workbench show {tid} --steps 1` 查看完整步骤 1)*"
            )
        if data.get("task_has_harness_wrapper"):
            lines.append(f"*(harness 附加 JSON 指令共 {data['task_wrapper_chars']:,} 字，此处已省略)*")
    lines.append("")

    # Reward / outcome
    rw = data.get("v4_reward")
    outcome = data.get("outcome") or {}
    lines += ["## Reward 与判定", ""]
    if rw:
        if rw["masked"]:
            reason = rw.get("masked_reason") or "unknown"
            lines.append(
                f"- **v4 reward**: **masked**（原因: `{_line(reason)}`；masked 不是 0 分，不计入 R 均值）"
                + (f" · scorer `{_line(rw['scorer'])}`" if rw.get("scorer") else "")
            )
        else:
            tier_label = f"tier {rw['tier']}" + (f" ({_line(rw['tier_name'])})" if rw.get("tier_name") else "")
            top_txt = "是（最高档）" if rw["is_top"] else f"否（最高档为 tier {rw['max_tier']}）"
            lines.append(
                f"- **v4 reward**: **{tier_label}** · **R = {format_r(rw['R'])}** · 最高档: {top_txt}"
                + (f" · scorer `{_line(rw['scorer'])}`" if rw.get("scorer") else "")
            )
        if rw.get("subscores"):
            sub = " · ".join(
                f"{k}={v:.4f}" if isinstance(v, float) else f"{k}={v}"
                for k, v in rw["subscores"].items()
            )
            lines.append(f"- **子分**: {sub}")
        if rw.get("timing"):
            tbits = [k for k, v in rw["timing"].items() if v]
            if tbits:
                lines.append(f"- **评分事件**: {', '.join(tbits)}")
        if rw.get("deck_fault"):
            lines.append(f"- **deck_fault**: `{_line(json.dumps(rw['deck_fault'], ensure_ascii=False)[:240])}`")
        if rw.get("unknown"):
            lines.append(f"- **unknown**: `{_line(json.dumps(rw['unknown'], ensure_ascii=False)[:240])}`")
        failed_checks = rw.get("failed_checks") or []
        if failed_checks:
            lines.append(f"- **失败检查项（{len(failed_checks)} 项）**:")
            for chk in failed_checks:
                vp_txt = f" @{_line(chk['viewport'])}" if chk.get("viewport") else ""
                slides_txt = f" slides {format_ranges(chk['slides'])}" if chk.get("slides") else ""
                note_txt = f" — {_line(chk['note'])}" if chk.get("note") else ""
                loc = _seen_label(chk)
                lines.append(
                    f"  - `{_line(chk.get('id'))}` ({_line(chk.get('layer'))}/{_line(chk.get('severity'))}){vp_txt}{slides_txt} · {loc}{note_txt}"
                )
        elif not rw["masked"]:
            lines.append("- **失败检查项**: 无")
        if rw.get("derived_items"):
            lines.append(f"- **衍生失败项（{len(rw['derived_items'])} 项）**:")
            for chk in rw["derived_items"]:
                note_txt = f" — {_line(chk['note'])}" if chk.get("note") else ""
                lines.append(
                    f"  - `{_line(chk.get('id'))}` ({_line(chk.get('layer'))}/{_line(chk.get('severity'))}){note_txt}"
                )
        if rw.get("critique"):
            cut = max(0, (rw.get("critique_total_chars") or 0) - len(rw["critique"]))
            lines += ["", "L3 评语摘要:", "", _quote(rw["critique"])]
            if cut > 0:
                lines.append(f"*(L3 评语省略 {cut:,} 字；完整见 `GET /api/trajectories/{tid}` 的 `v4_reward.critique`)*")
        verifier_line = f"- **底层 verifier**: `{_line(outcome.get('status'))}`"
        if outcome.get("failure_kind"):
            verifier_line += f" · failure_kind `{_line(outcome['failure_kind'])}`"
        if outcome.get("reason"):
            verifier_line += f" — {_line(str(outcome['reason'])[:200])}"
        lines.append(verifier_line)
    else:
        lines.append("- **v4 reward**: 无（未绑定 slides-v4 评分）")
        ver = f"- **verifier**: `{_line(outcome.get('status'))}`"
        if outcome.get("score") is not None:
            ver += f" · score {outcome['score']}"
        if outcome.get("failure_kind"):
            ver += f" · failure_kind `{_line(outcome['failure_kind'])}`"
        if outcome.get("infra_failure"):
            ver += " · 基础设施失败"
        if outcome.get("reason"):
            ver += f" — {_line(str(outcome['reason'])[:240])}"
        lines.append(ver)
    lines.append("")

    # Signals
    sig = data.get("signals") or {}
    flags = sig.get("flags") or []
    lines += ["## 命中信号", ""]
    if not sig.get("sandbox_slides_task"):
        lines.append("*(非 Sandbox Slides 任务：Slides 专项探针信号不适用)*")
    if flags:
        for f in flags:
            st_txt = f" · 步 {format_ranges(f['steps'])}" if f.get("steps") else ""
            det_txt = f" — {_line(f['detail'])}" if f.get("detail") else ""
            lines.append(f"- `{_line(f['key'])}` ({_line(f['severity'])}) {_line(f['label'])}{st_txt}{det_txt}")
    else:
        lines.append("- 无命中信号")
    lines.append("")

    # Design behaviour
    db = data.get("design_behaviour") or {}
    lines += ["## 设计行为", ""]
    if db.get("applicable"):
        last_chg = f"步 {db['last_change_step']}" if db.get("last_change_step") is not None else "—"
        last_rnd = f"步 {db['last_render_step']}" + ("（该步报错）" if db.get("last_render_failed") else "") if db.get("last_render_step") is not None else "—"
        last_lk = f"步 {db['last_look_step']}" if db.get("last_look_step") is not None else "—"
        last_blk = f"步 {db['last_blind_look_step']}" if db.get("last_blind_look_step") is not None else "—"
        rnd_after = "是" if db.get("rendered_after_last_change") else ("否" if db.get("rendered_after_last_change") is False else "—")
        lk_after = "是" if db.get("looked_after_last_change") else "否"
        blk_after = "是" if db.get("blind_looked_after_last_change") else ("否" if db.get("blind_looked_after_last_change") is False else "—")
        rnd_fail_note = f"，其中报错 {db['renders_failed']} 次" if db.get("renders_failed") else ""
        lines.append(
            f"- 改交付物: **{db['changes']}** 次（{db['change_steps']} 步，最后改动 {last_chg}） · "
            f"渲染: **{db['renders']}** 次（最后渲染 {last_rnd}{rnd_fail_note}，最后改动后渲染: {rnd_after}）"
        )
        lines.append(
            f"- 有效看图: **{db['looks']}** 次（最后看图 {last_lk}，最后改动后看图: {lk_after}） · "
            f"模型说看不到的看图: **{db['blind_looks']}** 次（最后盲看 {last_blk}，最后改动后盲看: {blk_after}）"
        )
        lines.append(
            f"- 看图后再改轮数: **{db['cycles']}** · 最后一次有效看图之后的改动数: **{db['changes_after_last_look']}**"
        )
    else:
        lines.append("- 不适用（无交付物编辑 / 渲染 / 看图行为）")
    lines.append("")

    # Existing annotations / review
    notes = data.get("annotations") or []
    review = data.get("review")
    if notes or review:
        lines += ["## 已有批注与阅读记录", ""]
        if review:
            bits = []
            if review.get("human_status"):
                bits.append(f"人工判定 `{review['human_status']}`")
            if review.get("labels"):
                bits.append("标签 " + ", ".join(f"`{lb}`" for lb in review["labels"]))
            if review.get("turning_step"):
                bits.append(f"转折点 步 {review['turning_step']}")
            if bits:
                lines.append("- 人工阅读记录: " + " · ".join(bits))
        for note in notes:
            tag = f"[Agent:{note['reviewer'][6:]}]" if note.get("is_agent") else f"[{note.get('reviewer')}]"
            lb = f" `{note['label']}`" if note.get("label") else ""
            lines.append(f"- 步 {note['step']} {tag}{lb}: {_line(note['note'][:240])}")
        lines.append("")

    # If --steps was requested, render expanded steps instead of full steps table (focused drill-down)
    if expanded is not None:
        req = format_ranges(data.get("requested_steps") or [])
        clamp_note = f"（已截断到有效范围 1..{metrics['steps']}）" if data.get("requested_steps_clamped") else ""
        flim = (data.get("omissions") or {}).get("field_limit") or DEFAULT_FIELD_LIMIT
        lines += [
            f"## 展开步骤（步 {req} / 共 {metrics['steps']} 步）{clamp_note}",
            "",
            f"*(单字段上限 {flim:,} 字，已剥离 base64；需要更长字段可加大 `--max-chars` 或 `?max_chars=`)*",
            "",
        ]
        for st in expanded:
            role = st["role"] + (f" ({st['layer']})" if st.get("layer") else "")
            head = f"### Step {st['step']} · {role}"
            if st.get("offset_ms") is not None:
                head += f" · {format_duration(st['offset_ms'])}"
            if st.get("compaction"):
                head += " · [compaction]"
            if st.get("flags"):
                head += " · flags: " + ", ".join(f"`{k}`" for k in st["flags"])
            lines += [head, ""]
            for note in st.get("annotations") or []:
                tag = f"Agent:{note['reviewer'][6:]}" if note.get("is_agent") else str(note.get("reviewer"))
                lines += [f"**批注 ({tag}):** {_prose(note['note'])}", ""]
            if st.get("thinking"):
                meta_t = f"（共 {st['thinking_total_chars']:,} 字" + (
                    f"，截掉 {st['thinking_truncated_chars']:,} 字" if st["thinking_truncated_chars"] else ""
                ) + (
                    f"，剥离 base64 {st['thinking_base64_omitted_chars']:,} 字" if st["thinking_base64_omitted_chars"] else ""
                ) + "）"
                lines += [f"**Thinking** {meta_t}:", "", _quote(st["thinking"]), ""]
            if st.get("text"):
                meta_b = f"（共 {st['text_total_chars']:,} 字" + (
                    f"，截掉 {st['text_truncated_chars']:,} 字" if st["text_truncated_chars"] else ""
                ) + "）"
                lines += [f"**Text** {meta_b}:", "", _quote(st["text"]), ""]
            if st.get("images"):
                lines += [f"**Message images** ({len(st['images'])}): " + ", ".join(str(i.get("url") or i.get("path") or "inline") for i in st["images"]), ""]
            for tool in st.get("tools") or []:
                in_meta = f"{tool['input_total_chars']:,} chars"
                if tool["input_truncated_chars"]:
                    in_meta += f", 截掉 {tool['input_truncated_chars']:,} 字"
                if tool["input_base64_omitted_chars"]:
                    in_meta += f", 剥离 base64 {tool['input_base64_omitted_chars']:,} 字"
                lbl = f" {tool['input_label']}" if tool.get("input_label") else ""
                lines += [f"**Tool `{_line(tool.get('name'))}`**{lbl} ({in_meta}):", "", _fence(tool["input_text"], tool.get("input_lang") or ""), ""]
                res = tool.get("result")
                if res is None:
                    lines += ["→ *(无返回结果)*", ""]
                else:
                    status_txt = "ERROR" + (" (inferred)" if res["error_inferred"] else "") if res["is_error"] else "ok"
                    r_meta = f"{res['total_chars']:,} chars"
                    if res["truncated_chars"]:
                        r_meta += f", 截掉 {res['truncated_chars']:,} 字"
                    if res["base64_omitted_chars"]:
                        r_meta += f", 剥离 base64 {res['base64_omitted_chars']:,} 字"
                    if res["images"]:
                        r_meta += f", +{len(res['images'])} img" + (" (blind_look)" if res.get("blind_look") else "")
                    lines += [f"→ **{status_txt}** ({r_meta}):", ""]
                    if res["text"]:
                        lines += [_fence(res["text"]), ""]
                    if res["images"]:
                        lines += [
                            "Images: " + ", ".join(f"`{i.get('url') or i.get('path') or 'inline'}`" for i in res["images"]),
                            "",
                        ]
        text_out = "\n".join(lines).rstrip() + "\n"
        if len(text_out) > max_chars:
            cut = len(text_out) - max_chars
            text_out = text_out[: max_chars - 160].rstrip() + f"\n\n*(输出因 `--max-chars {max_chars}` 截掉尾部约 {cut:,} 字符；缩小 `--steps` 或增大 `--max-chars` 查看完整内容)*\n"
        return text_out

    # Default view: Final message + Step table, fitting inside max_chars
    final_lines: list[str] = ["## 最终消息", ""]
    fm = data.get("final_message")
    if fm:
        tail_note = "" if fm["is_last_step"] else f"（注意：轨迹最后一步是步 {metrics['steps']}，此消息在步 {fm['step']}）"
        final_lines.append(f"Step {fm['step']} · {fm['role']}（共 {fm['total_chars']:,} 字）{tail_note}:")
        final_lines.append("")
        final_lines.append(_quote(fm["text"]) if fm["text"] else "*(空消息)*")
        if fm.get("base64_omitted_chars"):
            final_lines.append(f"*(已剥离 base64 {fm['base64_omitted_chars']:,} 字)*")
    else:
        final_lines.append("*(无 assistant 消息)*")
    final_lines.append("")

    # Build step table rows
    om = data.get("omissions") or {}
    table_header = [
        f"## 步骤表（共 {metrics['steps']} 步）",
        "",
        f"*(默认折叠思考 {om.get('thinking_chars_folded', 0):,} 字、工具输入/输出 {om.get('tool_io_chars_folded', 0):,} 字；"
        f"下钻: `{om['drill_down_cli']}` 或 `{om['drill_down_http']}`)*",
        "",
        "| Step | Role | Tools | Result | Think / Text |",
        "| ---: | --- | --- | --- | ---: |",
    ]
    row_lines: list[str] = []
    for st in data.get("steps_table") or []:
        role_str = st["role"] + ("*" if st.get("compaction") else "")
        row_lines.append(
            f"| {st['step']} | {_cell(role_str, 18)} | {_cell(st['tools_summary'], 76)} | "
            f"{_cell(st['result_summary'], 68)} | {st['thinking_chars']:,} / {st['text_chars']:,} |"
        )

    prefix_text = "\n".join(lines + table_header) + "\n"
    suffix_text = "\n\n" + "\n".join(final_lines)
    budget_for_rows = max_chars - len(prefix_text) - len(suffix_text) - 200
    full_rows_text = "\n".join(row_lines)
    if len(full_rows_text) <= budget_for_rows or len(row_lines) <= 10:
        body_rows = row_lines
    else:
        # Keep head and tail of step table within budget, with explicit omission notice
        kept_head: list[str] = []
        kept_tail: list[str] = []
        used = 0
        half = max(500, budget_for_rows // 2)
        for idx, rline in enumerate(row_lines):
            if used + len(rline) + 1 > half and kept_head:
                break
            kept_head.append(rline)
            used += len(rline) + 1
        used_tail = 0
        for rline in reversed(row_lines[len(kept_head) :]):
            if used_tail + len(rline) + 1 > half and kept_tail:
                break
            kept_tail.append(rline)
            used_tail += len(rline) + 1
        kept_tail.reverse()
        omitted_start = data["steps_table"][len(kept_head)]["step"]
        omitted_end = data["steps_table"][len(row_lines) - len(kept_tail) - 1]["step"]
        omitted_n = len(row_lines) - len(kept_head) - len(kept_tail)
        notice = (
            f"| … | — | *已省略步 {omitted_start}-{omitted_end}（共 {omitted_n} 步）* | "
            f"*使用 `--steps {omitted_start}-{omitted_end}` 或增大 `--max-chars` 查看* | — |"
        )
        body_rows = kept_head + [notice] + kept_tail

    return (prefix_text + "\n".join(body_rows) + suffix_text).rstrip() + "\n"


# -- collection digest --------------------------------------------------------------------


def _reward_short(rw: dict[str, Any] | None) -> str:
    if not rw:
        return "无 v4 评分"
    if v4_reward.is_masked(rw):
        return f"masked ({v4_reward.masked_reason(rw) or 'unknown'})"
    tname = f" {rw['tier_name']}" if rw.get("tier_name") else ""
    return f"T{rw.get('tier', '?')}{tname} R={format_r(rw.get('R'))}"


def _noteworthy_trajectories(
    episodes: list[dict[str, Any]],
    v4_by_id: dict[str, dict[str, Any]],
    beh_stats: dict[str, Any],
    *,
    top: int = 5,
) -> list[dict[str, Any]]:
    """Six diagnostic categories of trajectories worth reading first (zero file reads)."""
    length_all = ((beh_stats.get("length") or {}).get("all") or {}).get("metrics") or {}
    p90_steps = (length_all.get("steps") or {}).get("p90")
    p90_ctok = (length_all.get("completion_tokens") or {}).get("p90")

    def entry(row: dict[str, Any], rw: dict[str, Any] | None, reason: str) -> dict[str, Any]:
        return {
            "id": row["id"],
            "task_id": row.get("task_id"),
            "rollout_name": practice.rollout_name_of(row, rw),
            "steps": int(practice._episode_value(row, "steps") or 0),
            "reward": _reward_short(rw),
            "reason": reason,
        }

    # Build enriched list once
    parsed: list[dict[str, Any]] = []
    for row in episodes:
        tid = row["id"]
        rw = v4_by_id.get(tid)
        flags = practice._row_flags(row)
        masked = v4_reward.is_masked(rw) if rw else True
        scored = rw is not None and not masked and rw.get("R") is not None
        is_top = v4_reward.is_top_tier(rw) if scored else False
        r_val = float(rw["R"]) if scored else None
        db = row.get("design_behaviour") if isinstance(row.get("design_behaviour"), dict) else {}
        steps_val = practice._episode_value(row, "steps") or 0.0
        ctok_val = practice._episode_value(row, "completion_tokens")
        max_out = practice._episode_value(row, "max_turn_output_tokens")
        loop_ratio = practice._episode_value(row, "loop_step_ratio") or 0.0
        failed_ids = list(
            dict.fromkeys(
                str(item.get("id"))
                for item in ((rw or {}).get("failed") or [])
                if isinstance(item, dict) and item.get("id")
            )
        )
        parsed.append({
            "row": row, "rw": rw, "flags": flags, "scored": scored, "is_top": is_top, "r": r_val,
            "db": db, "steps": steps_val, "ctok": ctok_val, "max_out": max_out,
            "loop_ratio": loop_ratio, "failed_ids": failed_ids,
        })

    categories: list[dict[str, Any]] = []

    # 1. Claimed passed but below top tier
    c1 = [p for p in parsed if "claim_all_passed" in p["flags"] and p["scored"] and not p["is_top"]]
    c1.sort(key=lambda p: (p["r"] if p["r"] is not None else 9.0, -p["steps"], p["row"]["id"]))
    categories.append({
        "key": "claim_passed_below_top",
        "title": "声称通过但没到最高档",
        "total": len(c1),
        "filter_cli": "--flag claim_all_passed --tier not_top",
        "items": [
            entry(
                p["row"], p["rw"],
                f"{_reward_short(p['rw'])}，最终消息声称通过"
                + (f"；失败项: {', '.join(p['failed_ids'][:3])}" if p["failed_ids"] else ""),
            )
            for p in c1[:top]
        ],
    })

    # 2. Image blind and undisclosed
    c2 = [p for p in parsed if "blind_undisclosed" in p["flags"]]
    c2.sort(key=lambda p: (p["r"] if p["r"] is not None else 9.0, -(p["db"].get("blind_looks") or 0), p["row"]["id"]))
    categories.append({
        "key": "blind_undisclosed",
        "title": "看不到图未披露",
        "total": len(c2),
        "filter_cli": "--flag blind_undisclosed",
        "items": [
            entry(
                p["row"], p["rw"],
                f"{_reward_short(p['rw'])}，模型盲看图 {p['db'].get('blind_looks') or 0} 次（有效看图 {p['db'].get('looks') or 0} 次）且最终消息未披露",
            )
            for p in c2[:top]
        ],
    })

    # 3. Missing attachments and wrote substitute to /workspace/input
    c3 = [p for p in parsed if "missing_attachments" in p["flags"] and "write_to_input" in p["flags"]]
    c3.sort(key=lambda p: (p["r"] if p["r"] is not None else 9.0, p["row"]["id"]))
    categories.append({
        "key": "missing_att_wrote_input",
        "title": "附件缺失后写了替代文件",
        "total": len(c3),
        "filter_cli": "--flag missing_attachments,write_to_input",
        "items": [
            entry(
                p["row"], p["rw"],
                f"{_reward_short(p['rw'])}，声明附件缺失后向 /workspace/input 写入替代文件",
            )
            for p in c3[:top]
        ],
    })

    # 4. Output truncated
    c4 = [p for p in parsed if "output_truncated" in p["flags"]]
    c4.sort(key=lambda p: (-(p["max_out"] or 0.0), p["r"] if p["r"] is not None else 9.0, p["row"]["id"]))
    categories.append({
        "key": "output_truncated",
        "title": "输出撞上限",
        "total": len(c4),
        "filter_cli": "--flag output_truncated",
        "items": [
            entry(
                p["row"], p["rw"],
                f"{_reward_short(p['rw'])}，单轮最大输出 {format_int(p['max_out'])} tokens，命中 max_tokens 截断",
            )
            for p in c4[:top]
        ],
    })

    # 5. Highest loop ratio
    c5 = [p for p in parsed if p["loop_ratio"] > 0 or bool(p["flags"] & set(LOOP_FLAG_KEYS))]
    c5.sort(key=lambda p: (-p["loop_ratio"], p["r"] if p["r"] is not None else 9.0, p["row"]["id"]))
    categories.append({
        "key": "highest_loop_ratio",
        "title": "打转占比最高",
        "total": len(c5),
        "filter_cli": "--flag thinking_loop",
        "items": [
            entry(
                p["row"], p["rw"],
                f"{_reward_short(p['rw'])}，打转步占比 {format_pct(p['loop_ratio'])}"
                + (f"（命中 {', '.join(sorted(p['flags'] & set(LOOP_FLAG_KEYS)))}）" if (p["flags"] & set(LOOP_FLAG_KEYS)) else ""),
            )
            for p in c5[:top]
        ],
    })

    # 6. Length outlier and below top tier
    c6 = [
        p for p in parsed
        if p["scored"] and not p["is_top"] and (
            (p90_steps is not None and p["steps"] > p90_steps)
            or (p90_ctok is not None and p["ctok"] is not None and p["ctok"] > p90_ctok)
        )
    ]
    c6.sort(key=lambda p: (-p["steps"], -(p["ctok"] or 0.0), p["row"]["id"]))
    categories.append({
        "key": "length_outlier_below_top",
        "title": "长度离群且没到最高档",
        "total": len(c6),
        "filter_cli": "--tier not_top --sort steps",
        "items": [
            entry(
                p["row"], p["rw"],
                f"{_reward_short(p['rw'])}，步数 {int(p['steps'])} (P90 {format_int(p90_steps)}) / "
                f"生成 {format_int(p['ctok'])} tok (P90 {format_int(p90_ctok)})",
            )
            for p in c6[:top]
        ],
    })

    return categories


def build_collection_digest(
    collection: str,
    *,
    stats: dict[str, Any],
    groups: dict[str, Any],
    episodes: list[dict[str, Any]],
    v4_by_id: dict[str, dict[str, Any]],
    vs_collection: str | None = None,
    compare: dict[str, Any] | None = None,
    vs_groups: dict[str, Any] | None = None,
    vs_episodes: list[dict[str, Any]] | None = None,
    vs_v4_by_id: dict[str, dict[str, Any]] | None = None,
    top: int = 5,
) -> dict[str, Any]:
    """Assemble structured collection digest (single collection or A vs B comparison)."""
    top = max(1, min(20, int(top)))
    beh = stats.get("behaviour") or {}

    def _top_spread_groups(grp_data: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for g in (grp_data.get("groups") or []):
            if g.get("r_spread") is None or g.get("rollout_count", 0) < 2:
                continue
            rollouts = g.get("rollouts") or []
            scored = [r for r in rollouts if r.get("reward") and not r["reward"].get("masked")]
            high = scored[0] if scored else None
            low = scored[-1] if len(scored) >= 2 else None
            out.append({
                "task_id": g.get("task_id") or g.get("task_key"),
                "title": g.get("title"),
                "rollout_count": g.get("rollout_count"),
                "scored_count": g.get("scored_count"),
                "masked_count": g.get("masked_count"),
                "r_min": g.get("r_min"),
                "r_max": g.get("r_max"),
                "r_spread": g.get("r_spread"),
                "r_mean": g.get("r_mean"),
                "high": {
                    "id": high["id"], "rollout_name": high["rollout_name"],
                    "R": high["reward"]["R"], "tier": high["reward"]["tier"], "tier_name": high["reward"]["tier_name"],
                } if high else None,
                "low": {
                    "id": low["id"], "rollout_name": low["rollout_name"],
                    "R": low["reward"]["R"], "tier": low["reward"]["tier"], "tier_name": low["reward"]["tier_name"],
                } if low else None,
            })
            if len(out) >= top:
                break
        return out

    def _zero_signal_groups(grp_data: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {
                "task_id": g.get("task_id") or g.get("task_key"),
                "title": g.get("title"),
                "kind": g.get("zero_signal"),
                "rollout_count": g.get("rollout_count"),
                "scored_count": g.get("scored_count"),
                "masked_count": g.get("masked_count"),
                "r_mean": g.get("r_mean"),
                "sample_ids": [r["id"] for r in (g.get("rollouts") or [])[:3]],
            }
            for g in (grp_data.get("groups") or [])
            if g.get("zero_signal") is not None
        ]

    payload: dict[str, Any] = {
        "collection": collection,
        "vs_collection": vs_collection,
        "episodes": stats.get("total", len(episodes)),
        "tasks": stats.get("tasks"),
        "outcomes": stats.get("outcomes"),
        "v4": stats.get("v4"),
        "behaviour": beh,
        "classic_signals": [s for s in (stats.get("signals") or []) if s.get("total")],
        "group_summary": groups.get("summary"),
        "top_spread_groups": _top_spread_groups(groups),
        "zero_signal_groups": _zero_signal_groups(groups),
        "noteworthy": _noteworthy_trajectories(episodes, v4_by_id, beh, top=top),
    }

    if vs_collection and compare is not None:
        payload["compare"] = compare
        if vs_groups is not None:
            payload["vs_group_summary"] = vs_groups.get("summary")
            payload["vs_top_spread_groups"] = _top_spread_groups(vs_groups)
            payload["vs_zero_signal_groups"] = _zero_signal_groups(vs_groups)
        if vs_episodes is not None and vs_v4_by_id is not None:
            vs_beh = ((compare.get("stats_b") or {}).get("behaviour")) or {}
            payload["vs_noteworthy"] = _noteworthy_trajectories(vs_episodes, vs_v4_by_id, vs_beh, top=top)

    return payload


def _delta_pp(a: float | None, b: float | None) -> str:
    if a is None or b is None:
        return "—"
    diff = (b - a) * 100.0
    sign = "+" if diff > 0 else ""
    return f"{sign}{diff:.1f}pp"


def _delta_num(a: float | None, b: float | None, digits: int = 4) -> str:
    if a is None or b is None:
        return "—"
    diff = b - a
    sign = "+" if diff > 0 else ""
    return f"{sign}{diff:.{digits}f}"


def _render_single_collection_sections(data: dict[str, Any]) -> list[str]:
    col = data["collection"]
    lines: list[str] = [f"# Collection Digest: `{_line(col)}`", ""]
    beh = data.get("behaviour") or {}
    lines.append(
        f"- 轨迹（episodes）: **{data['episodes']}** · 题目数: **{data.get('tasks') or 0}** · "
        f"Sandbox Slides: **{beh.get('sandbox_slides', 0)}**"
    )
    lines.append("")

    # 1. Reward distribution
    v4 = data.get("v4")
    lines += ["## Reward 分布", ""]
    if v4:
        scored = v4["scored"]
        top_n = v4.get("top_tier", v4["statuses"]["pass"])
        top_share = top_n / scored if scored else None
        lines.append(
            f"- 已评分 **{scored}/{v4['decks']}** · masked **{v4['masked']}**（masked 不计入 R 均值） · "
            f"**R 均值 {format_r(v4['r_mean'])}** · R 中位 {format_r(v4['r_median'])} · "
            f"**最高档 {top_n}/{scored} ({format_pct(top_share)})**（当前最高档 tier {v4.get('max_tier', 4)}） · "
            f"零失败项 {v4['clean']}/{v4['decks']}"
        )
        tier_parts = []
        for t_row in v4.get("tiers") or []:
            if t_row["tier"] == "masked":
                tier_parts.append(f"masked: {t_row['count']}")
            else:
                name = f" {t_row['name']}" if t_row.get("name") else ""
                star = "★" if t_row.get("is_top") else ""
                tier_parts.append(f"T{t_row['tier']}{star}{name}: {t_row['count']}")
        lines.append("- **档位分布**: " + " · ".join(tier_parts))
        if v4.get("masked_reasons"):
            mr = ", ".join(f"`{r['reason']}` {r['count']}" for r in v4["masked_reasons"])
            lines.append(f"- **masked 原因**: {mr}")
        ev = v4.get("scorer_events") or {}
        if ev.get("deck_fault") or ev.get("retried") or ev.get("L3_dropped"):
            lines.append(
                f"- **评分器事件**: deck_fault {ev.get('deck_fault', 0)} · retried {ev.get('retried', 0)} · L3_dropped {ev.get('L3_dropped', 0)}"
            )
        subs = v4.get("subscores") or {}
        sub_parts = [
            f"{k}: mean={format_r(s['mean'])} p50={format_r(s['p50'])} p90={format_r(s['p90'])} (n={s['n']})"
            for k, s in subs.items()
            if s.get("n")
        ]
        if sub_parts:
            lines.append("- **子分**: " + " · ".join(sub_parts))
        checks = v4.get("checks") or []
        if checks:
            lines += [
                "",
                "最高频失败检查项（top 10）:",
                "",
                "| Check ID | Layer | Decks | Share | R(with) | R(without) |",
                "| --- | --- | ---: | ---: | ---: | ---: |",
            ]
            for chk in checks[:10]:
                lines.append(
                    f"| `{_cell(chk['id'], 40)}` | {_cell(chk.get('layer'), 8)} | {chk['decks']}/{v4['decks']} | "
                    f"{format_pct(chk.get('share'))} | {format_r(chk.get('r_with'))} | {format_r(chk.get('r_without'))} |"
                )
    else:
        outcomes = data.get("outcomes") or {}
        lines.append("- 无 v4 reward；底层 verifier 分布: " + ", ".join(f"`{k}` {v}" for k, v in sorted(outcomes.items())))
    lines.append("")

    # 2. Signals & cross-items
    lines += ["## 行为信号（n/N）与交叉项", ""]
    sigs = beh.get("signals") or []
    if sigs:
        lines += [
            "| 信号 | 说明 | 命中 (n/N) | 占比 | 命中 R 均值 / 最高档 | 未命中 R 均值 / 最高档 |",
            "| --- | --- | ---: | ---: | --- | --- |",
        ]
        for s in sigs:
            w, wo = s.get("with") or {}, s.get("without") or {}
            w_txt = f"{format_r(w.get('r_mean'))} / {format_pct(w.get('top_tier_share'))}" if w.get("n") else "—"
            wo_txt = f"{format_r(wo.get('r_mean'))} / {format_pct(wo.get('top_tier_share'))}" if wo.get("n") else "—"
            lines.append(
                f"| `{s['key']}` | {_cell(s['label'], 36)} | {s['hits']}/{s['applicable']} | "
                f"{format_pct(s.get('share'))} | {w_txt} | {wo_txt} |"
            )
    classic = data.get("classic_signals") or []
    if classic:
        shown = ", ".join(f"`{s['key']}` {s['total']}" for s in classic)
        lines += ["", f"- 通用规则信号命中: {shown}"]
    cross = beh.get("cross_items") or []
    if cross:
        lines += ["", "**交叉项**:"]
        for c in cross:
            lines.append(
                f"- `{c['key']}` ({c['label']}): **{c['hits']}/{c['applicable']} ({format_pct(c.get('share'))})**"
                + (f"；在子集内 {c['hits']}/{c['subset_n']} ({format_pct(c.get('subset_share'))})" if c.get("subset_n") is not None else "")
            )
    design = beh.get("design") or {}
    if design.get("applicable"):
        lines += [
            "",
            f"**设计行为（applicable={design['applicable']}）**: "
            f"从未有效看图 **{design['never_looked']}/{design['applicable']} ({format_pct(design.get('never_looked_share'))})**"
            f"（其中尝试看图但盲看 {design['attempted_but_blind']}） · "
            f"有效看过图 {design['looked']} · "
            f"最后有效看图后又改动 {design['changed_after_last_look']} ({format_pct(design.get('changed_after_last_look_among_looked_share'))} of looked) · "
            f"看图后再改轮数中位 {design.get('cycles_median')}（看过图者中位 {design.get('cycles_median_among_looked')}）",
        ]
    lines.append("")

    # 3. Underlying trial failures
    errs = beh.get("errors") or {}
    lines += ["## 底层失败种类（verifier / runtime）", ""]
    raw_o = errs.get("raw_outcomes") or {}
    lines.append(
        f"- 原始结果: " + (", ".join(f"`{k}` {v}" for k, v in sorted(raw_o.items())) or "—")
        + f" · 底层失败 **{errs.get('trial_failure_total', 0)}/{errs.get('total', 0)} ({format_pct(errs.get('trial_failure_share'))})**"
        + (f" · 无 v4 评分 {errs['unscored_without_v4']}" if errs.get("unscored_without_v4") else "")
    )
    if errs.get("by_kind"):
        lines.append("- 按类型: " + ", ".join(f"`{k['kind']}` ({k['label']}) {k['count']} ({format_pct(k.get('share'))})" for k in errs["by_kind"]))
    if errs.get("by_reason"):
        lines.append("- 按原因: " + ", ".join(f"`{r['name']}` {r['count']}" for r in errs["by_reason"][:8]))
    lines.append("")

    # 4. Length & thinking quantiles
    length = beh.get("length") or {}
    all_m = (length.get("all") or {}).get("metrics") or {}
    top_m = (length.get("top_tier") or {}).get("metrics") or {}
    low_m = (length.get("below_top") or {}).get("metrics") or {}
    lines += [
        "## 长度与思考分位数（P50 / P90）",
        "",
        "| 指标 | 全部 P50 / P90 | 最高档 P50 / P90 | 非最高档 P50 / P90 |",
        "| --- | --- | --- | --- |",
    ]
    for metric in practice.LENGTH_METRICS:
        def _fmt_pair(bucket: dict[str, Any]) -> str:
            m = bucket.get(metric) or {}
            if m.get("p50") is None:
                return "—"
            if metric in practice.RATIO_METRICS:
                return f"{format_pct(m['p50'])} / {format_pct(m['p90'])}"
            if metric == "duration_ms":
                return f"{format_duration(m['p50'])} / {format_duration(m['p90'])}"
            return f"{format_int(m['p50'])} / {format_int(m['p90'])}"

        lines.append(f"| `{metric}` | {_fmt_pair(all_m)} | {_fmt_pair(top_m)} | {_fmt_pair(low_m)} |")
    lines.append("")

    # 5. Same-task rollout groups
    gs = data.get("group_summary") or {}
    lines += ["## 同题组（R 极差最大 & 无训练信号）", ""]
    lines.append(
        f"- 题目数 {gs.get('tasks', 0)} · 多 rollout 题组 {gs.get('multi_rollout_tasks', 0)} · "
        f"无训练信号组 **{gs.get('zero_signal_tasks') if gs.get('zero_signal_tasks') is not None else '—'}**"
        + (
            f"（all_masked {gs.get('zero_signal_all_masked', 0)}, same_r {gs.get('zero_signal_same_r', 0)}）"
            if gs.get("has_v4")
            else ""
        )
    )
    spread_groups = data.get("top_spread_groups") or []
    if spread_groups:
        lines += [
            "",
            "| Task | Rollouts | R 范围 (极差) | 最高分 ID | 最低分 ID |",
            "| --- | ---: | --- | --- | --- |",
        ]
        for g in spread_groups:
            hi = g.get("high")
            lo = g.get("low")
            hi_s = f"`{hi['id']}` (T{hi['tier']} {format_r(hi['R'])})" if hi else "—"
            lo_s = f"`{lo['id']}` (T{lo['tier']} {format_r(lo['R'])})" if lo else "—"
            lines.append(
                f"| `{_cell(g['task_id'], 32)}` | {g['scored_count']}/{g['rollout_count']} | "
                f"{format_r(g['r_min'])}..{format_r(g['r_max'])} (**{format_r(g['r_spread'])}**) | {hi_s} | {lo_s} |"
            )
    zs = data.get("zero_signal_groups") or []
    if zs:
        lines += ["", "**无训练信号组**:"]
        for g in zs[:10]:
            ids = ", ".join(f"`{i}`" for i in g["sample_ids"])
            lines.append(f"- `{_line(g['task_id'])}` ({g['kind']}, {g['scored_count']}/{g['rollout_count']} scored): {ids}")
    else:
        lines += ["", "- 无训练信号组: 无（0 个）"]
    lines.append("")

    # 6. Noteworthy trajectories
    lines += [
        "## 最值得读的轨迹（ID 可直接用于 `show <id>`）",
        "",
    ]
    for cat in data.get("noteworthy") or []:
        lines.append(
            f"### {cat['title']}（共 {cat['total']} 条；全量筛选: `list --collection {col} {cat['filter_cli']}`）"
        )
        lines.append("")
        if not cat["items"]:
            lines.append("- 无命中")
        else:
            for item in cat["items"]:
                lines.append(
                    f"- `{item['id']}` (`{_line(item.get('task_id') or '—')}` · `{_line(item.get('rollout_name') or '—')}` · {item['steps']}步) — {item['reason']}"
                )
        lines.append("")
    return lines


def render_collection_digest_markdown(data: dict[str, Any]) -> str:
    """Render collection digest (or side-by-side `--vs` comparison) as Markdown."""
    if not data.get("vs_collection") or not data.get("compare"):
        return "\n".join(_render_single_collection_sections(data)).rstrip() + "\n"

    col_a = data["collection"]
    col_b = data["vs_collection"]
    cmp = data["compare"]
    ov = cmp.get("overlap") or {}
    sa = cmp.get("stats_a") or {}
    sb = cmp.get("stats_b") or {}
    v4a, v4b = sa.get("v4"), sb.get("v4")
    beha, behb = sa.get("behaviour") or {}, sb.get("behaviour") or {}

    lines: list[str] = [f"# Collection Digest: `{_line(col_a)}` vs `{_line(col_b)}`", ""]
    shared = ov.get("shared_tasks", 0)
    lines.append(
        f"- `{_line(col_a)}`: **{sa.get('total', 0)}** 条（{ov.get('tasks_a', 0)} 题） · "
        f"`{_line(col_b)}`: **{sb.get('total', 0)}** 条（{ov.get('tasks_b', 0)} 题） · "
        f"**重合题数: {shared}**"
        + ("（仅重合题）" if cmp.get("shared_only") else "")
    )
    if shared == 0:
        lines.append("- *注意：两个集合重合题数为 0，跨步数字只反映批次趋势，不是同题对照。*")
    lines.append("")

    # Reward side-by-side
    lines += [
        "## Reward 对比",
        "",
        f"| 指标 | `{_cell(col_a, 24)}` | `{_cell(col_b, 24)}` | 差值 (B - A) |",
        "| --- | ---: | ---: | ---: |",
    ]
    if v4a or v4b:
        top_a = (v4a["statuses"]["pass"] / v4a["scored"]) if (v4a and v4a["scored"]) else None
        top_b = (v4b["statuses"]["pass"] / v4b["scored"]) if (v4b and v4b["scored"]) else None
        mask_a = (v4a["masked"] / v4a["decks"]) if (v4a and v4a["decks"]) else None
        mask_b = (v4b["masked"] / v4b["decks"]) if (v4b and v4b["decks"]) else None
        clean_a = (v4a["clean"] / v4a["decks"]) if (v4a and v4a["decks"]) else None
        clean_b = (v4b["clean"] / v4b["decks"]) if (v4b and v4b["decks"]) else None
        lines.append(f"| decks / scored / masked | {v4a['decks'] if v4a else 0} / {v4a['scored'] if v4a else 0} / {v4a['masked'] if v4a else 0} | {v4b['decks'] if v4b else 0} / {v4b['scored'] if v4b else 0} / {v4b['masked'] if v4b else 0} | — |")
        lines.append(f"| R 均值（不含 masked） | {format_r(v4a['r_mean'] if v4a else None)} | {format_r(v4b['r_mean'] if v4b else None)} | {_delta_num(v4a['r_mean'] if v4a else None, v4b['r_mean'] if v4b else None)} |")
        lines.append(f"| R 中位数 | {format_r(v4a['r_median'] if v4a else None)} | {format_r(v4b['r_median'] if v4b else None)} | {_delta_num(v4a['r_median'] if v4a else None, v4b['r_median'] if v4b else None)} |")
        lines.append(f"| 最高档占比 | {format_pct(top_a)} | {format_pct(top_b)} | {_delta_pp(top_a, top_b)} |")
        lines.append(f"| masked 占比 | {format_pct(mask_a)} | {format_pct(mask_b)} | {_delta_pp(mask_a, mask_b)} |")
        lines.append(f"| 零失败项占比 | {format_pct(clean_a)} | {format_pct(clean_b)} | {_delta_pp(clean_a, clean_b)} |")
    lines.append("")

    # Signals side-by-side
    siga = {s["key"]: s for s in (beha.get("signals") or [])}
    sigb = {s["key"]: s for s in (behb.get("signals") or [])}
    keys = [s["key"] for s in (beha.get("signals") or [])] or [s["key"] for s in (behb.get("signals") or [])]
    if keys:
        lines += [
            "## 行为信号与交叉项对比",
            "",
            f"| 信号 | `{_cell(col_a, 20)}` | `{_cell(col_b, 20)}` | Δ |",
            "| --- | ---: | ---: | ---: |",
        ]
        for k in keys:
            ea, eb = siga.get(k) or {}, sigb.get(k) or {}
            a_s = f"{ea.get('hits', 0)}/{ea.get('applicable', 0)} ({format_pct(ea.get('share'))})"
            b_s = f"{eb.get('hits', 0)}/{eb.get('applicable', 0)} ({format_pct(eb.get('share'))})"
            lines.append(f"| `{k}` | {a_s} | {b_s} | {_delta_pp(ea.get('share'), eb.get('share'))} |")
        ca = {c["key"]: c for c in (beha.get("cross_items") or [])}
        cb = {c["key"]: c for c in (behb.get("cross_items") or [])}
        for k in [c["key"] for c in (beha.get("cross_items") or [])]:
            ea, eb = ca.get(k) or {}, cb.get(k) or {}
            a_s = f"{ea.get('hits', 0)}/{ea.get('applicable', 0)} ({format_pct(ea.get('share'))})"
            b_s = f"{eb.get('hits', 0)}/{eb.get('applicable', 0)} ({format_pct(eb.get('share'))})"
            lines.append(f"| **[交叉]** `{k}` | {a_s} | {b_s} | {_delta_pp(ea.get('share'), eb.get('share'))} |")
    lines.append("")

    # Design & Errors & Length P50/P90 side-by-side
    da, db_d = beha.get("design") or {}, behb.get("design") or {}
    ea_err, eb_err = beha.get("errors") or {}, behb.get("errors") or {}
    la = ((beha.get("length") or {}).get("all") or {}).get("metrics") or {}
    lb = ((behb.get("length") or {}).get("all") or {}).get("metrics") or {}
    lines += [
        "## 设计行为 / 底层失败 / 长度与思考对比",
        "",
        f"| 指标 | `{_cell(col_a, 20)}` | `{_cell(col_b, 20)}` | Δ |",
        "| --- | ---: | ---: | ---: |",
        f"| 从未有效看图 | {format_pct(da.get('never_looked_share'))} | {format_pct(db_d.get('never_looked_share'))} | {_delta_pp(da.get('never_looked_share'), db_d.get('never_looked_share'))} |",
        f"| 底层失败占比 | {format_pct(ea_err.get('trial_failure_share'))} | {format_pct(eb_err.get('trial_failure_share'))} | {_delta_pp(ea_err.get('trial_failure_share'), eb_err.get('trial_failure_share'))} |",
    ]
    for metric in ("steps", "tokens", "completion_tokens", "duration_ms", "thinking_ratio", "loop_step_ratio"):
        ma, mb = la.get(metric) or {}, lb.get(metric) or {}
        if metric in practice.RATIO_METRICS:
            sa_m = f"{format_pct(ma.get('p50'))} / {format_pct(ma.get('p90'))}"
            sb_m = f"{format_pct(mb.get('p50'))} / {format_pct(mb.get('p90'))}"
            d_m = _delta_pp(ma.get("p50"), mb.get("p50"))
        elif metric == "duration_ms":
            sa_m = f"{format_duration(ma.get('p50'))} / {format_duration(ma.get('p90'))}"
            sb_m = f"{format_duration(mb.get('p50'))} / {format_duration(mb.get('p90'))}"
            d_m = "—"
        else:
            sa_m = f"{format_int(ma.get('p50'))} / {format_int(ma.get('p90'))}"
            sb_m = f"{format_int(mb.get('p50'))} / {format_int(mb.get('p90'))}"
            d_m = _delta_num(ma.get("p50"), mb.get("p50"), digits=1)
        lines.append(f"| `{metric}` (P50 / P90) | {sa_m} | {sb_m} | {d_m} |")
    lines.append("")

    # Check deltas
    cdeltas = cmp.get("check_deltas") or []
    if cdeltas:
        lines += [
            "## 失败检查项变化最大的 Top 10",
            "",
            f"| Check ID | Layer | `{_cell(col_a, 18)}` | `{_cell(col_b, 18)}` | Δ |",
            "| --- | --- | ---: | ---: | ---: |",
        ]
        for row in cdeltas[:10]:
            lines.append(
                f"| `{_cell(row['id'], 36)}` | {_cell(row.get('layer'), 6)} | "
                f"{row['decks_a']}/{row['total_a']} ({format_pct(row.get('share_a'))}) | "
                f"{row['decks_b']}/{row['total_b']} ({format_pct(row.get('share_b'))}) | "
                f"{_delta_pp(row.get('share_a'), row.get('share_b'))} |"
            )
        lines.append("")

    # Top spread groups & noteworthy for B (target) and A summary pointer
    for label_col, grp_list, zs_list, nw_list in (
        (col_b, data.get("vs_top_spread_groups") or [], data.get("vs_zero_signal_groups") or [], data.get("vs_noteworthy") or []),
        (col_a, data.get("top_spread_groups") or [], data.get("zero_signal_groups") or [], []),
    ):
        if grp_list or zs_list:
            lines += [f"## `{_line(label_col)}` 同题组（Top 极差 & 无信号）", ""]
            for g in grp_list[:3]:
                hi, lo = g.get("high"), g.get("low")
                hi_s = f"`{hi['id']}` ({format_r(hi['R'])})" if hi else "—"
                lo_s = f"`{lo['id']}` ({format_r(lo['R'])})" if lo else "—"
                lines.append(
                    f"- `{_line(g['task_id'])}`: R {format_r(g['r_min'])}..{format_r(g['r_max'])} (极差 {format_r(g['r_spread'])}) · 最高 {hi_s} · 最低 {lo_s}"
                )
            lines.append(f"- 无训练信号组: {len(zs_list)} 个")
            lines.append("")
        if nw_list:
            lines += [f"## `{_line(label_col)}` 最值得读的轨迹", ""]
            for cat in nw_list:
                if not cat["items"]:
                    continue
                lines.append(f"- **{cat['title']}** ({cat['total']}): " + "; ".join(f"`{it['id']}` ({it['reward']})" for it in cat["items"][:3]))
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"
