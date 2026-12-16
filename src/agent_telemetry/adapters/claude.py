"""Stateless one-shot adapter for Claude Code session JSONL logs."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..schema import TelemetryEvent
from .common import build_session_summary_event, extract_asset_and_step

_RE_SLUG_DRIVE = re.compile(r"^([A-Za-z])--(.+)$")


def _decode_project_slug(path: Path) -> str | None:
    """Fallback decoder for Claude project folder names like 'D--dendrite'."""
    parent = path.parent.name
    if parent == "subagents":
        parent = path.parents[2].name if len(path.parents) > 2 else ""
    m = _RE_SLUG_DRIVE.match(parent)
    if not m:
        return None
    drive, rest = m.group(1), m.group(2).replace("-", "\\")
    candidate = f"{drive}:\\{rest}"
    return candidate


def parse_claude_session(path: Path) -> TelemetryEvent:
    """Convert a Claude Code project session JSONL into a canonical TelemetryEvent."""
    st = path.stat()
    line_count = 0
    json_errors = 0

    session_id: str | None = None
    cwd: str | None = None
    permission_mode: str | None = None
    title: str | None = None
    first_ts: str | None = None
    last_ts: str | None = None
    prompt_texts: list[str] = []

    # Deduplicate streaming/multi-block assistant responses by message.id
    usage_by_msg_id: dict[str, tuple[str | None, dict[str, Any]]] = {}
    seen_tool_ids: set[str] = set()
    exec_calls = 0
    other_tool_calls = 0
    image_count = 0
    compactions = 0
    user_turns = 0
    is_subagent = path.parent.name == "subagents"
    last_cost_state: dict[str, Any] | None = None
    has_stop_hook = False

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                if not raw_line.strip():
                    continue
                line_count += 1
                try:
                    obj = json.loads(raw_line)
                except json.JSONDecodeError:
                    json_errors += 1
                    continue

                if not isinstance(obj, dict):
                    json_errors += 1
                    continue

                ts = obj.get("timestamp")
                if isinstance(ts, str):
                    if first_ts is None:
                        first_ts = ts
                    last_ts = ts

                session_id = obj.get("sessionId") or session_id
                rec_type = obj.get("type")

                if rec_type == "relocated":
                    cwd = obj.get("relocatedCwd") or cwd
                elif rec_type == "attachment":
                    att = obj.get("attachment")
                    if isinstance(att, dict) and isinstance(att.get("snapshot"), dict):
                        cwd = att["snapshot"].get("workingDirectory") or cwd
                elif rec_type in ("custom-title", "ai-title"):
                    title = obj.get("customTitle") or obj.get("aiTitle") or title
                elif rec_type == "cost-state":
                    last_cost_state = obj
                elif rec_type == "system":
                    sub = obj.get("subtype")
                    if sub == "compact_boundary":
                        compactions += 1
                    elif sub == "stop_hook_summary":
                        has_stop_hook = True
                elif rec_type == "user":
                    permission_mode = obj.get("permissionMode") or permission_mode
                    msg = obj.get("message")
                    if isinstance(msg, dict):
                        content = msg.get("content")
                        if isinstance(content, str):
                            user_turns += 1
                            prompt_texts.append(content)
                        elif isinstance(content, list):
                            has_text = False
                            for item in content:
                                if not isinstance(item, dict):
                                    continue
                                itype = item.get("type")
                                if itype == "image":
                                    image_count += 1
                                elif itype == "text":
                                    has_text = True
                                    prompt_texts.append(str(item.get("text") or ""))
                                elif itype == "tool_result":
                                    sub_content = item.get("content")
                                    if isinstance(sub_content, list):
                                        for sc in sub_content:
                                            if isinstance(sc, dict) and sc.get("type") == "image":
                                                image_count += 1
                            if has_text:
                                user_turns += 1
                elif rec_type == "assistant":
                    msg = obj.get("message")
                    if isinstance(msg, dict):
                        mid = str(msg.get("id") or f"line_{line_count}")
                        m_model = msg.get("model")
                        if isinstance(msg.get("usage"), dict):
                            usage_by_msg_id[mid] = (m_model, msg["usage"])
                        for item in msg.get("content") or []:
                            if not isinstance(item, dict) or item.get("type") != "tool_use":
                                continue
                            tid = str(item.get("id") or f"{mid}_{exec_calls + other_tool_calls}")
                            if tid in seen_tool_ids:
                                continue
                            seen_tool_ids.add(tid)
                            tname = str(item.get("name") or "")
                            if tname in ("Bash", "PowerShell", "bash", "powershell"):
                                exec_calls += 1
                            else:
                                other_tool_calls += 1
    except OSError as exc:
        json_errors += 1
        prompt_texts.append(f"read_error:{exc}")

    effective_sid = str(session_id or path.stem)
    if not cwd:
        cwd = _decode_project_slug(path)

    # Pick primary model (prefer non-haiku / highest token model from cost-state or last assistant msg)
    primary_model: str | None = None
    if last_cost_state and isinstance(last_cost_state.get("modelUsage"), dict):
        mu = last_cost_state["modelUsage"]
        if mu:
            primary_model = max(
                mu.items(),
                key=lambda kv: (
                    float(kv[1].get("costUSD") or 0.0),
                    int(kv[1].get("cacheReadInputTokens") or 0) + int(kv[1].get("inputTokens") or 0),
                ),
            )[0]
    if not primary_model:
        for m_name, _ in reversed(list(usage_by_msg_id.values())):
            if m_name and m_name != "<synthetic>":
                primary_model = m_name
                break

    # Compute per-roundtrip context distribution from deduplicated assistant messages
    ctxs: list[int] = []
    asst_uncached = 0
    asst_cached = 0
    asst_cache_create = 0
    asst_out = 0
    asst_thinking = 0
    for _, u in usage_by_msg_id.values():
        inp = int(u.get("input_tokens") or 0)
        cc = int(u.get("cache_creation_input_tokens") or 0)
        cr = int(u.get("cache_read_input_tokens") or 0)
        out = int(u.get("output_tokens") or 0)
        otd = u.get("output_tokens_details")
        thk = int(otd.get("thinking_tokens") or 0) if isinstance(otd, dict) else 0
        ctx_len = inp + cc + cr
        if ctx_len > 0:
            ctxs.append(ctx_len)
        asst_uncached += inp + cc
        asst_cache_create += cc
        asst_cached += cr
        asst_out += out
        asst_thinking += thk

    if ctxs:
        ctxs_sorted = sorted(ctxs)
        ctx_min, ctx_max = ctxs_sorted[0], ctxs_sorted[-1]
        ctx_median = ctxs_sorted[len(ctxs_sorted) // 2]
        ctx_mean = round(sum(ctxs_sorted) / len(ctxs_sorted), 1)
    else:
        ctx_min = ctx_max = ctx_median = 0
        ctx_mean = 0.0

    # Prefer cost-state totals if present (captures all billed models + USD cost)
    cost_usd: float | None = None
    lines_added: int | None = None
    lines_removed: int | None = None
    if last_cost_state and isinstance(last_cost_state.get("modelUsage"), dict):
        cost_usd = float(last_cost_state.get("totalCostUSD") or 0.0)
        lines_added = last_cost_state.get("totalLinesAdded")
        lines_removed = last_cost_state.get("totalLinesRemoved")
        mu_vals = list(last_cost_state["modelUsage"].values())
        raw_in = sum(int(v.get("inputTokens") or 0) for v in mu_vals)
        cache_create = sum(int(v.get("cacheCreationInputTokens") or 0) for v in mu_vals)
        cached_tokens = sum(int(v.get("cacheReadInputTokens") or 0) for v in mu_vals)
        uncached_tokens = raw_in + cache_create
        input_tokens = uncached_tokens + cached_tokens
        output_tokens = sum(int(v.get("outputTokens") or 0) for v in mu_vals)
        reasoning_tokens = sum(int(v.get("thinkingTokens") or 0) for v in mu_vals)
    else:
        cache_create = asst_cache_create
        cached_tokens = asst_cached
        uncached_tokens = asst_uncached
        input_tokens = uncached_tokens + cached_tokens
        output_tokens = asst_out
        reasoning_tokens = asst_thinking

    roundtrips = len(usage_by_msg_id)
    missing_fields: list[str] = []
    if line_count == 0 or (json_errors == line_count and line_count > 0):
        schema_status = "broken"
        missing_fields.append("valid_jsonl_records")
    else:
        if not session_id:
            missing_fields.append("sessionId")
        if not primary_model and roundtrips > 0:
            missing_fields.append("model")
        if roundtrips == 0 and last_cost_state is None:
            missing_fields.append("token_usage")
        if json_errors > 0:
            missing_fields.append(f"json_parse_errors:{json_errors}")
        schema_status = "degraded" if missing_fields else "ok"

    if schema_status == "broken":
        status = "broken"
    elif roundtrips == 0 and last_cost_state is None:
        status = "empty"
    elif has_stop_hook or last_cost_state is not None:
        status = "ok"
    else:
        status = "in_progress_or_unclosed"

    asset, step = extract_asset_and_step(prompt_texts)
    return build_session_summary_event(
        event_id=f"claude:{effective_sid}",
        runtime="claude_code",
        model=primary_model,
        mode="subagent" if is_subagent else (permission_mode or "default"),
        session_id=effective_sid,
        cwd=cwd,
        started_at=first_ts,
        ended_at=last_ts,
        status=status,
        schema_status=schema_status,
        missing_fields=missing_fields,
        asset=asset,
        step=step,
        turns=user_turns,
        roundtrips=roundtrips,
        input_tokens=input_tokens,
        cached_tokens=cached_tokens,
        uncached_tokens=uncached_tokens,
        output_tokens=output_tokens,
        reasoning_tokens=reasoning_tokens,
        compactions=compactions,
        compaction_in=0,
        compaction_out=0,
        ctx_min=ctx_min,
        ctx_median=ctx_median,
        ctx_mean=ctx_mean,
        ctx_max=ctx_max,
        exec_calls=exec_calls,
        wait_calls=0,
        other_tool_calls=other_tool_calls,
        polling_calls=0,
        image_count=image_count,
        truncation_count=0,
        cost_usd=cost_usd,
        extra_body={
            "title": title,
            "is_subagent": is_subagent,
            "cache_creation_tokens": cache_create,
            "lines_added": lines_added,
            "lines_removed": lines_removed,
            "file_name": path.name,
            "file_size_bytes": st.st_size,
            "line_count": line_count,
        },
    )
