"""Stateless one-shot adapter for Codex rollout-*.jsonl logs with Fail-Loud schema checks."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..schema import TelemetryEvent
from .common import build_session_summary_event, extract_asset_and_step

_RE_YIELD_MS = re.compile(r'["\']?yield_time_ms["\']?\s*:\s*(\d+)')


def parse_codex_rollout(path: Path) -> TelemetryEvent:
    """Convert a Codex rollout-*.jsonl file into a canonical TelemetryEvent."""
    st = path.stat()
    line_count = 0
    json_errors = 0

    session_id: str | None = None
    thread_id: str | None = None
    cwd: str | None = None
    source: str | None = None
    model: str | None = None
    effort: str | None = None
    approval_policy: str | None = None
    sandbox_type: str | None = None

    first_ts: str | None = None
    last_ts: str | None = None
    prompt_texts: list[str] = []

    tur_usages: list[dict[str, int]] = []
    tc_total: dict[str, int] | None = None
    rate_limits: list[dict[str, Any]] = []
    compactions = 0
    compaction_resp_ids: set[str] = set()
    compaction_in = 0
    compaction_out = 0

    exec_calls = 0
    wait_calls = 0
    other_tool_calls = 0
    polling_calls = 0
    image_count = 0
    truncation_count = 0
    has_task_complete = False
    has_turn_aborted = False
    turn_ids: set[str] = set()
    tur_records: list[dict[str, Any]] = []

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

                rec_type = obj.get("type")
                pl = obj.get("payload")
                if not isinstance(pl, dict):
                    pl = {}

                if rec_type == "session_meta":
                    session_id = pl.get("session_id") or pl.get("id") or session_id
                    thread_id = pl.get("id") or thread_id
                    cwd = pl.get("cwd") or cwd
                    source = pl.get("source") or source

                elif rec_type == "turn_context":
                    model = pl.get("model") or model
                    effort = pl.get("effort") or effort
                    approval_policy = pl.get("approval_policy") or approval_policy
                    sp = pl.get("sandbox_policy")
                    if isinstance(sp, dict):
                        sandbox_type = sp.get("type") or sandbox_type

                elif rec_type == "compacted":
                    compactions += 1
                    crid = pl.get("compaction_response_id")
                    if isinstance(crid, str):
                        compaction_resp_ids.add(crid)

                elif rec_type == "token_usage_record":
                    if pl.get("turn_id"):
                        turn_ids.add(str(pl["turn_id"]))
                    model = pl.get("model") or model
                    usage = pl.get("usage")
                    if isinstance(usage, dict):
                        tur_records.append(pl)
                        tur_usages.append(
                            {
                                "input": int(usage.get("input_tokens") or 0),
                                "cached": int(usage.get("cached_input_tokens") or 0),
                                "output": int(usage.get("output_tokens") or 0),
                                "reasoning": int(usage.get("reasoning_output_tokens") or 0),
                            }
                        )

                elif rec_type == "event_msg":
                    et = pl.get("type")
                    if et == "thread_settings_applied":
                        ts_obj = pl.get("thread_settings")
                        if isinstance(ts_obj, dict):
                            model = ts_obj.get("model") or model
                            effort = ts_obj.get("reasoning_effort") or effort
                            approval_policy = ts_obj.get("approval_policy") or approval_policy
                    elif et == "task_complete":
                        has_task_complete = True
                    elif et == "turn_aborted":
                        has_turn_aborted = True
                    elif et == "token_count":
                        info = pl.get("info")
                        if isinstance(info, dict) and isinstance(info.get("total_token_usage"), dict):
                            ttu = info["total_token_usage"]
                            tc_total = {
                                "input": int(ttu.get("input_tokens") or 0),
                                "cached": int(ttu.get("cached_input_tokens") or 0),
                                "output": int(ttu.get("output_tokens") or 0),
                                "reasoning": int(ttu.get("reasoning_output_tokens") or 0),
                            }
                        rl = pl.get("rate_limits")
                        if isinstance(rl, dict):
                            rate_limits.append(rl)

                elif rec_type == "response_item":
                    rt = pl.get("type")
                    if rt == "message" and pl.get("role") == "user":
                        for item in pl.get("content") or []:
                            if isinstance(item, dict) and item.get("type") == "input_text":
                                txt = item.get("text")
                                if isinstance(txt, str) and not txt.startswith("# AGENTS.md"):
                                    prompt_texts.append(txt)
                    elif rt in ("function_call", "custom_tool_call"):
                        cname = str(pl.get("name") or "")
                        raw_args = pl.get("arguments") or pl.get("input") or ""
                        args_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args)
                        if cname in ("exec", "exec_command"):
                            exec_calls += 1
                            for ym in _RE_YIELD_MS.findall(args_str):
                                if int(ym) <= 1000:
                                    polling_calls += 1
                        elif cname == "wait":
                            wait_calls += 1
                            try:
                                parsed_args = json.loads(args_str)
                                yt = parsed_args.get("yield_time_ms")
                                if yt is not None and int(yt) <= 1000:
                                    polling_calls += 1
                            except Exception:
                                pass
                        else:
                            other_tool_calls += 1
                    elif rt in ("function_call_output", "custom_tool_call_output"):
                        out = pl.get("output")
                        if isinstance(out, list):
                            for item in out:
                                if isinstance(item, dict):
                                    if item.get("type") == "input_image":
                                        image_count += 1
                                    else:
                                        tx = str(item.get("text") or "")
                                        if "Warning: truncated output" in tx or "Code Mode session output limit reached" in tx:
                                            truncation_count += 1
                        elif isinstance(out, str) and "Warning: truncated output" in out:
                            truncation_count += 1
    except OSError as exc:
        json_errors += 1
        prompt_texts.append(f"read_error:{exc}")

    for rec in tur_records:
        if rec.get("response_id") in compaction_resp_ids:
            u = rec["usage"]
            compaction_in += int(u.get("input_tokens") or 0)
            compaction_out += int(u.get("output_tokens") or 0)

    effective_sid = str(thread_id or session_id or path.stem)

    missing_fields: list[str] = []
    if line_count == 0 or (json_errors == line_count and line_count > 0):
        schema_status = "broken"
        missing_fields.append("valid_jsonl_records")
    else:
        if not session_id and not thread_id:
            missing_fields.append("session_meta.session_id")
        if not model:
            missing_fields.append("model")
        if not tur_usages and tc_total is None:
            missing_fields.append("token_usage")
        if (tur_usages or tc_total) and not rate_limits:
            missing_fields.append("rate_limits")
        if json_errors > 0:
            missing_fields.append(f"json_parse_errors:{json_errors}")
        schema_status = "degraded" if missing_fields else "ok"

    if tur_usages:
        total_in = sum(u["input"] for u in tur_usages)
        total_cached = sum(u["cached"] for u in tur_usages)
        total_out = sum(u["output"] for u in tur_usages)
        total_reasoning = sum(u["reasoning"] for u in tur_usages)
        ctxs = sorted(u["input"] for u in tur_usages)
        ctx_min, ctx_max, ctx_median = ctxs[0], ctxs[-1], ctxs[len(ctxs) // 2]
        ctx_mean = round(total_in / len(ctxs), 1)
        roundtrips = len(tur_usages)
    elif tc_total is not None:
        total_in = tc_total["input"]
        total_cached = tc_total["cached"]
        total_out = tc_total["output"]
        total_reasoning = tc_total["reasoning"]
        ctx_min = ctx_max = ctx_median = 0
        ctx_mean = 0.0
        roundtrips = 0
    else:
        total_in = total_cached = total_out = total_reasoning = 0
        ctx_min = ctx_max = ctx_median = 0
        ctx_mean = 0.0
        roundtrips = 0

    uncached_in = max(0, total_in - total_cached)

    q5_start = q5_end = q7_start = q7_end = None
    cred_start = cred_end = None
    if rate_limits:
        first_rl, last_rl = rate_limits[0], rate_limits[-1]
        q5_start = (first_rl.get("primary") or {}).get("used_percent")
        q5_end = (last_rl.get("primary") or {}).get("used_percent")
        q7_start = (first_rl.get("secondary") or {}).get("used_percent")
        q7_end = (last_rl.get("secondary") or {}).get("used_percent")
        c0 = (first_rl.get("credits") or {}).get("balance")
        c1 = (last_rl.get("credits") or {}).get("balance")
        cred_start = float(c0) if c0 is not None else None
        cred_end = float(c1) if c1 is not None else None

    q5_delta = round(q5_end - q5_start, 2) if (q5_start is not None and q5_end is not None) else None
    q7_delta = round(q7_end - q7_start, 2) if (q7_start is not None and q7_end is not None) else None

    if schema_status == "broken":
        status = "broken"
    elif has_task_complete:
        status = "ok"
    elif has_turn_aborted:
        status = "aborted"
    elif roundtrips == 0:
        status = "empty"
    else:
        status = "in_progress_or_unclosed"

    asset, step = extract_asset_and_step(prompt_texts)
    return build_session_summary_event(
        event_id=f"codex:{effective_sid}",
        runtime="codex",
        model=model,
        mode=effort,
        session_id=effective_sid,
        cwd=cwd,
        started_at=first_ts,
        ended_at=last_ts,
        status=status,
        schema_status=schema_status,
        missing_fields=missing_fields,
        asset=asset,
        step=step,
        turns=len(turn_ids) if turn_ids else (1 if roundtrips else 0),
        roundtrips=roundtrips,
        input_tokens=total_in,
        cached_tokens=total_cached,
        uncached_tokens=uncached_in,
        output_tokens=total_out,
        reasoning_tokens=total_reasoning,
        compactions=compactions,
        compaction_in=compaction_in,
        compaction_out=compaction_out,
        ctx_min=ctx_min,
        ctx_median=ctx_median,
        ctx_mean=ctx_mean,
        ctx_max=ctx_max,
        exec_calls=exec_calls,
        wait_calls=wait_calls,
        other_tool_calls=other_tool_calls,
        polling_calls=polling_calls,
        image_count=image_count,
        truncation_count=truncation_count,
        quota_5h_delta=q5_delta,
        extra_body={
            "parent_session_id": session_id,
            "source": source,
            "file_name": path.name,
            "file_size_bytes": st.st_size,
            "line_count": line_count,
            "approval_policy": approval_policy,
            "sandbox_type": sandbox_type,
            "quota_5h_start_pct": q5_start,
            "quota_5h_end_pct": q5_end,
            "quota_5h_delta_pct": q5_delta,
            "quota_7d_start_pct": q7_start,
            "quota_7d_end_pct": q7_end,
            "quota_7d_delta_pct": q7_delta,
            "credits_start": cred_start,
            "credits_end": cred_end,
        },
    )
