"""Shared helpers for building canonical agent.session.summary TelemetryEvents."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import resolve_project_meta
from ..schema import MetricPoint, TelemetryEvent, build_resource, now_unix_ns

_RE_STEP = re.compile(r"\b(STEP\s*\d+(?:-[A-Z0-9]+)?)\b", re.IGNORECASE)
_RE_ASSET_BRIEF = re.compile(r"Art[/\\]([A-Za-z0-9_-]+)[/\\](?:Work|Source|Concept)", re.IGNORECASE)
_RE_WIN_PATH = re.compile(r"([A-Za-z]:\\[^\s\"'<>|*?`]+|[A-Za-z]:/[^\s\"'<>|*?`]+)")


def parse_iso_ns(ts: str | None) -> int | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1_000_000_000)
    except Exception:
        return None


def extract_asset_and_step(texts: list[str]) -> tuple[str | None, str | None]:
    combined = "\n".join(texts)
    asset: str | None = None
    step: str | None = None
    m_asset = _RE_ASSET_BRIEF.search(combined)
    if m_asset:
        asset = m_asset.group(1)
    m_step = _RE_STEP.search(combined)
    if m_step:
        step = re.sub(r"\s+", " ", m_step.group(1).upper())
    return asset, step


def step_category(step: str | None) -> str:
    if not step:
        return "unspecified"
    return step.lower().replace(" ", "_")


def infer_cwd_from_texts(texts: list[str]) -> str | None:
    """Best-effort workspace/repo root detection from paths mentioned in transcripts."""
    counts: dict[str, int] = {}
    for txt in texts:
        for raw in _RE_WIN_PATH.findall(txt):
            cleaned = raw.rstrip(".,;:)]}>'\"")
            try:
                p = Path(cleaned)
                for candidate in (p, *p.parents):
                    if (
                        (candidate / ".telemetry.json").is_file()
                        or (candidate / ".git").exists()
                        or (candidate / ".lore").exists()
                    ):
                        key = str(candidate)
                        counts[key] = counts.get(key, 0) + 1
                        break
            except OSError:
                continue
    if not counts:
        return None
    return max(counts.items(), key=lambda kv: kv[1])[0]


def build_session_summary_event(
    *,
    event_id: str,
    runtime: str,
    model: str | None,
    mode: str | None,
    session_id: str,
    cwd: str | None,
    started_at: str | None,
    ended_at: str | None,
    status: str,
    schema_status: str,
    missing_fields: list[str],
    asset: str | None,
    step: str | None,
    turns: int,
    roundtrips: int,
    input_tokens: int,
    cached_tokens: int,
    uncached_tokens: int,
    output_tokens: int,
    reasoning_tokens: int,
    compactions: int,
    compaction_in: int,
    compaction_out: int,
    ctx_min: int,
    ctx_median: int,
    ctx_mean: float,
    ctx_max: int,
    exec_calls: int,
    wait_calls: int,
    other_tool_calls: int,
    polling_calls: int,
    image_count: int,
    truncation_count: int,
    extra_body: dict[str, Any] | None = None,
    extra_attributes: dict[str, Any] | None = None,
    extra_metrics: list[MetricPoint] | None = None,
    cost_usd: float | None = None,
    quota_5h_delta: float | None = None,
) -> TelemetryEvent:
    proj_meta = resolve_project_meta(cwd) if cwd else {"project": "unknown", "env": "dev"}
    t0_ns = parse_iso_ns(started_at)
    t1_ns = parse_iso_ns(ended_at)
    duration_sec = round((t1_ns - t0_ns) / 1e9, 2) if (t0_ns and t1_ns and t1_ns >= t0_ns) else 0.0
    event_ts_ns = t1_ns or t0_ns or now_unix_ns()

    resource = build_resource(
        project=proj_meta["project"],
        env=proj_meta["env"],
        service_name="agent-session",
        agent_runtime=runtime,
        agent_model=model or "unknown",
        agent_mode=mode or "unknown",
    )

    body: dict[str, Any] = {
        "session_id": session_id,
        "cwd": cwd,
        "started_at": started_at,
        "ended_at": ended_at,
        "duration_sec": duration_sec,
        "status": status,
        "schema_status": schema_status,
        "missing_fields": missing_fields,
        "asset": asset,
        "step": step,
        "turns": turns,
        "api_roundtrips": roundtrips,
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_tokens,
        "uncached_input_tokens": uncached_tokens,
        "output_tokens": output_tokens,
        "reasoning_tokens": reasoning_tokens,
        "compactions": compactions,
        "compaction_input_tokens": compaction_in,
        "compaction_output_tokens": compaction_out,
        "ctx_min": ctx_min,
        "ctx_median": ctx_median,
        "ctx_mean": ctx_mean,
        "ctx_max": ctx_max,
        "exec_calls": exec_calls,
        "wait_calls": wait_calls,
        "other_tool_calls": other_tool_calls,
        "polling_calls": polling_calls,
        "image_count": image_count,
        "truncation_count": truncation_count,
    }
    if cost_usd is not None:
        body["cost_usd"] = round(cost_usd, 6)
    if extra_body:
        body.update(extra_body)

    attributes: dict[str, Any] = {
        "session_id": session_id,
        "agent.runtime": runtime,
        "agent.model": model or "unknown",
        "status": status,
        "schema_status": schema_status,
    }
    if asset:
        attributes["asset"] = asset
    if step:
        attributes["step"] = step
    if missing_fields:
        attributes["missing_fields"] = ",".join(missing_fields)
    if extra_attributes:
        attributes.update(extra_attributes)

    base_labels = {
        "project": proj_meta["project"],
        "env": proj_meta["env"],
        "service_name": "agent-session",
        "agent_runtime": runtime,
        "agent_model": model or "unknown",
        "agent_mode": mode or "unknown",
        "step_category": step_category(step),
        "status": status,
        "schema_status": schema_status,
    }

    metrics: list[MetricPoint] = [
        MetricPoint(
            name="agent_collect_runs_total",
            value=1.0,
            kind="counter",
            labels=base_labels,
            timestamp_ns=event_ts_ns,
        )
    ]
    if schema_status != "ok":
        metrics.append(
            MetricPoint(
                name="telemetry_schema_errors_total",
                value=1.0,
                kind="counter",
                labels=base_labels,
                timestamp_ns=event_ts_ns,
            )
        )
    if roundtrips > 0:
        metrics.extend(
            [
                MetricPoint(
                    name="agent_session_context_mean_tokens",
                    value=float(ctx_mean),
                    kind="gauge",
                    labels=base_labels,
                    timestamp_ns=event_ts_ns,
                ),
                MetricPoint(
                    name="agent_session_context_max_tokens",
                    value=float(ctx_max),
                    kind="gauge",
                    labels=base_labels,
                    timestamp_ns=event_ts_ns,
                ),
            ]
        )
    if quota_5h_delta is not None:
        metrics.append(
            MetricPoint(
                name="agent_session_quota_5h_delta_percent",
                value=float(quota_5h_delta),
                kind="gauge",
                labels={**base_labels, "window": "5h"},
                timestamp_ns=event_ts_ns,
            )
        )
    if cost_usd is not None:
        metrics.append(
            MetricPoint(
                name="agent_session_cost_usd",
                value=float(round(cost_usd, 6)),
                kind="gauge",
                unit="USD",
                labels=base_labels,
                timestamp_ns=event_ts_ns,
            )
        )
    if extra_metrics:
        metrics.extend(extra_metrics)

    severity = "ERROR" if schema_status == "broken" else ("WARN" if schema_status == "degraded" else "INFO")
    return TelemetryEvent(
        event_id=event_id,
        event_name="agent.session.summary",
        timestamp_ns=event_ts_ns,
        severity=severity,
        resource=resource,
        attributes=attributes,
        body=body,
        metrics=metrics,
    )
