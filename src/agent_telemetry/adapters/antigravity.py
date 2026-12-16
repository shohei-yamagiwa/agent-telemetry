"""Stateless one-shot adapter for Antigravity transcript.jsonl / transcript_full.jsonl."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..schema import TelemetryEvent
from .common import build_session_summary_event, extract_asset_and_step, infer_cwd_from_texts


def _conversation_id_from_path(path: Path) -> str:
    # Expected layout: .../<conv_id>/.system_generated/logs/transcript[_full].jsonl
    if len(path.parents) >= 3 and path.parent.name == "logs" and path.parents[1].name == ".system_generated":
        return path.parents[2].name
    return path.stem


def parse_antigravity_transcript(path: Path) -> TelemetryEvent:
    """Convert an Antigravity transcript JSONL into a canonical TelemetryEvent."""
    # Prefer untruncated transcript_full.jsonl in the same folder when transcript.jsonl is passed.
    source_path = path
    if path.name == "transcript.jsonl":
        full_candidate = path.with_name("transcript_full.jsonl")
        if full_candidate.is_file():
            source_path = full_candidate

    st = source_path.stat()
    line_count = 0
    json_errors = 0

    conv_id = _conversation_id_from_path(source_path)
    first_ts: str | None = None
    last_ts: str | None = None
    model: str | None = None

    user_turns = 0
    planner_calls = 0
    compactions = 0
    compaction_in = 0
    compaction_out = 0
    exec_calls = 0
    other_tool_calls = 0

    uncached_in = 0
    cached_in = 0
    output_tokens = 0
    ctxs: list[int] = []
    texts_for_context: list[str] = []
    truncated_records = 0

    try:
        with source_path.open("r", encoding="utf-8", errors="replace") as fh:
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

                ts = obj.get("created_at")
                if isinstance(ts, str):
                    if first_ts is None:
                        first_ts = ts
                    last_ts = ts

                if obj.get("truncated_fields"):
                    truncated_records += 1

                rec_type = obj.get("type")
                content = obj.get("content")
                if isinstance(content, str):
                    texts_for_context.append(content)

                if rec_type == "USER_INPUT":
                    user_turns += 1
                elif rec_type == "PLANNER_RESPONSE":
                    planner_calls += 1
                    model = obj.get("model") or model
                    u_in = int(obj.get("input_tokens") or 0)
                    c_in = int(obj.get("cache_read_tokens") or 0)
                    out = int(obj.get("output_tokens") or 0)
                    uncached_in += u_in
                    cached_in += c_in
                    output_tokens += out
                    ctx_len = u_in + c_in
                    if ctx_len > 0:
                        ctxs.append(ctx_len)

                    for tc in obj.get("tool_calls") or []:
                        if not isinstance(tc, dict):
                            continue
                        tname = str(tc.get("name") or "")
                        if tname == "run_command":
                            exec_calls += 1
                        else:
                            other_tool_calls += 1
                        args = tc.get("args")
                        if args is not None:
                            texts_for_context.append(json.dumps(args, ensure_ascii=False))
                elif rec_type == "CHECKPOINT":
                    compactions += 1
                    u_in = int(obj.get("input_tokens") or 0)
                    c_in = int(obj.get("cache_read_tokens") or 0)
                    out = int(obj.get("output_tokens") or 0)
                    compaction_in += u_in + c_in
                    compaction_out += out
                    uncached_in += u_in
                    cached_in += c_in
                    output_tokens += out
    except OSError as exc:
        json_errors += 1
        texts_for_context.append(f"read_error:{exc}")

    if ctxs:
        ctxs_sorted = sorted(ctxs)
        ctx_min, ctx_max = ctxs_sorted[0], ctxs_sorted[-1]
        ctx_median = ctxs_sorted[len(ctxs_sorted) // 2]
        ctx_mean = round(sum(ctxs_sorted) / len(ctxs_sorted), 1)
    else:
        ctx_min = ctx_max = ctx_median = 0
        ctx_mean = 0.0

    roundtrips = planner_calls + compactions
    total_in = uncached_in + cached_in

    missing_fields: list[str] = []
    if line_count == 0 or (json_errors == line_count and line_count > 0):
        schema_status = "broken"
        missing_fields.append("valid_jsonl_records")
    else:
        if planner_calls == 0:
            missing_fields.append("PLANNER_RESPONSE")
        if planner_calls > 0 and not model:
            missing_fields.append("model")
        if planner_calls > 0 and total_in == 0:
            missing_fields.append("token_usage")
        if json_errors > 0:
            missing_fields.append(f"json_parse_errors:{json_errors}")
        schema_status = "degraded" if missing_fields else "ok"

    if schema_status == "broken":
        status = "broken"
    elif roundtrips == 0:
        status = "empty"
    else:
        status = "ok"

    cwd = infer_cwd_from_texts(texts_for_context)
    asset, step = extract_asset_and_step(texts_for_context)
    return build_session_summary_event(
        event_id=f"antigravity:{conv_id}",
        runtime="antigravity",
        model=model,
        mode="agent",
        session_id=conv_id,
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
        input_tokens=total_in,
        cached_tokens=cached_in,
        uncached_tokens=uncached_in,
        output_tokens=output_tokens,
        reasoning_tokens=0,
        compactions=compactions,
        compaction_in=compaction_in,
        compaction_out=compaction_out,
        ctx_min=ctx_min,
        ctx_median=ctx_median,
        ctx_mean=ctx_mean,
        ctx_max=ctx_max,
        exec_calls=exec_calls,
        wait_calls=0,
        other_tool_calls=other_tool_calls,
        polling_calls=0,
        image_count=0,
        truncation_count=truncated_records,
        extra_body={
            "file_name": source_path.name,
            "file_size_bytes": st.st_size,
            "line_count": line_count,
            "note": "transcript.jsonl retains recent window if conversation compacted",
        },
    )
