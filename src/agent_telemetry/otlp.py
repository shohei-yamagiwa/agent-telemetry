"""Pure-stdlib OTLP/HTTP JSON payload builder and sender for Grafana Cloud."""
from __future__ import annotations

import base64
import gzip
import json
import urllib.error
import urllib.request
from collections import defaultdict
from typing import Any

from . import __version__
from .config import Credentials
from .schema import TelemetryEvent, now_unix_ns

_SEVERITY_NUMBERS: dict[str, int] = {
    "TRACE": 1,
    "DEBUG": 5,
    "INFO": 9,
    "WARN": 13,
    "WARNING": 13,
    "ERROR": 17,
    "FATAL": 21,
}

# OTLP AggregationTemporality: 2 == CUMULATIVE (required by Grafana Cloud Mimir/Prometheus)
AGGREGATION_TEMPORALITY_CUMULATIVE = 2


def to_otlp_any_value(value: Any) -> dict[str, Any]:
    """Convert Python primitive/list/dict to OTLP AnyValue JSON."""
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, (list, tuple)):
        return {"arrayValue": {"values": [to_otlp_any_value(v) for v in value]}}
    if isinstance(value, dict):
        return {
            "kvlistValue": {
                "values": [
                    {"key": str(k), "value": to_otlp_any_value(v)}
                    for k, v in value.items()
                    if v is not None
                ]
            }
        }
    return {"stringValue": str(value)}


def dict_to_otlp_attributes(attrs: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"key": str(k), "value": to_otlp_any_value(v)}
        for k, v in sorted(attrs.items())
        if v is not None
    ]


def _resource_key(resource: dict[str, str]) -> tuple[tuple[str, str], ...]:
    return tuple(sorted((str(k), str(v)) for k, v in resource.items()))


def build_otlp_logs_payload(
    events: list[TelemetryEvent],
    *,
    observed_time_ns: int | None = None,
) -> dict[str, Any]:
    """Build an OTLP ExportLogsServiceRequest JSON payload grouped by resource."""
    grouped: dict[tuple[tuple[str, str], ...], list[TelemetryEvent]] = defaultdict(list)
    for ev in events:
        grouped[_resource_key(ev.resource)].append(ev)

    obs_ns_str = str(int(observed_time_ns if observed_time_ns is not None else now_unix_ns()))
    resource_logs: list[dict[str, Any]] = []
    for res_items, group_events in grouped.items():
        res_dict = dict(res_items)
        log_records: list[dict[str, Any]] = []
        for ev in group_events:
            attrs = dict(ev.attributes)
            attrs.setdefault("event.name", ev.event_name)
            attrs.setdefault("event.id", ev.event_id)
            sev_text = ev.severity.upper()
            sev_num = _SEVERITY_NUMBERS.get(sev_text, 9)
            body_obj = {
                "event_name": ev.event_name,
                "event_id": ev.event_id,
                **ev.body,
            }
            ts_str = str(int(ev.timestamp_ns))
            log_records.append(
                {
                    "timeUnixNano": ts_str,
                    "observedTimeUnixNano": obs_ns_str,
                    "severityNumber": sev_num,
                    "severityText": sev_text,
                    "body": {"stringValue": json.dumps(body_obj, ensure_ascii=False, separators=(",", ":"))},
                    "attributes": dict_to_otlp_attributes(attrs),
                }
            )
        resource_logs.append(
            {
                "resource": {"attributes": dict_to_otlp_attributes(res_dict)},
                "scopeLogs": [
                    {
                        "scope": {"name": "agent-telemetry", "version": __version__},
                        "logRecords": log_records,
                    }
                ],
            }
        )
    return {"resourceLogs": resource_logs}


def build_otlp_metrics_payload(
    metric_entries: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build an OTLP ExportMetricsServiceRequest JSON payload.

    Each entry in metric_entries has:
      resource, name, kind ("counter"|"gauge"), unit, value (cumulative for counter),
      labels, timestamp_ns, start_time_ns (for counters)
    """
    grouped: dict[tuple[tuple[str, str], ...], dict[tuple[str, str, str], list[dict[str, Any]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for item in metric_entries:
        rk = _resource_key(item["resource"])
        mk = (str(item["name"]), str(item["kind"]), str(item.get("unit", "1")))
        grouped[rk][mk].append(item)

    resource_metrics: list[dict[str, Any]] = []
    for res_items, by_metric in grouped.items():
        metrics_list: list[dict[str, Any]] = []
        for (name, kind, unit), points in by_metric.items():
            data_points: list[dict[str, Any]] = []
            for p in points:
                dp: dict[str, Any] = {
                    "attributes": dict_to_otlp_attributes(p.get("labels") or {}),
                    "timeUnixNano": str(int(p["timestamp_ns"])),
                    "asDouble": float(p["value"]),
                }
                if kind == "counter":
                    dp["startTimeUnixNano"] = str(int(p["start_time_ns"]))
                data_points.append(dp)

            metric_obj: dict[str, Any] = {"name": name, "unit": unit}
            if kind == "counter":
                metric_obj["sum"] = {
                    "dataPoints": data_points,
                    "aggregationTemporality": AGGREGATION_TEMPORALITY_CUMULATIVE,
                    "isMonotonic": True,
                }
            else:
                metric_obj["gauge"] = {"dataPoints": data_points}
            metrics_list.append(metric_obj)

        resource_metrics.append(
            {
                "resource": {"attributes": dict_to_otlp_attributes(dict(res_items))},
                "scopeMetrics": [
                    {
                        "scope": {"name": "agent-telemetry", "version": __version__},
                        "metrics": metrics_list,
                    }
                ],
            }
        )
    return {"resourceMetrics": resource_metrics}


def _build_basic_auth(instance_id: str, api_token: str) -> str:
    raw = f"{instance_id}:{api_token}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


class OtlpSendError(RuntimeError):
    """Raised when an OTLP HTTP export returns a non-2xx status or transport error."""


def post_otlp_json(
    credentials: Credentials,
    signal_path: str,
    payload: dict[str, Any],
) -> tuple[int, str]:
    """POST an OTLP JSON payload to `<endpoint>/<signal_path>` (e.g. 'v1/logs')."""
    url = f"{credentials.otlp_endpoint}/{signal_path.lstrip('/')}"
    body_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": _build_basic_auth(credentials.instance_id, credentials.api_token),
    }
    if credentials.use_gzip:
        body_bytes = gzip.compress(body_bytes)
        headers["Content-Encoding"] = "gzip"

    req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=credentials.timeout_sec) as resp:
            resp_text = resp.read().decode("utf-8", errors="replace")
            _check_partial_success(signal_path, resp_text)
            return resp.status, resp_text
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise OtlpSendError(f"OTLP HTTP {exc.code} on {signal_path}: {err_body[:300]}") from exc
    except urllib.error.URLError as exc:
        raise OtlpSendError(f"OTLP connection error on {signal_path}: {exc.reason}") from exc


def _check_partial_success(signal_path: str, resp_text: str) -> None:
    """Fail loud if OTLP gateway accepted HTTP 200 but rejected records via partialSuccess."""
    if not resp_text.strip():
        return
    try:
        data = json.loads(resp_text)
    except json.JSONDecodeError:
        return
    ps = data.get("partialSuccess") if isinstance(data, dict) else None
    if not isinstance(ps, dict):
        return
    for key in ("rejectedLogRecords", "rejectedDataPoints", "rejectedSpans"):
        val = ps.get(key)
        if val and int(val) > 0:
            msg = ps.get("errorMessage") or "partial rejection"
            raise OtlpSendError(f"OTLP partialSuccess rejection on {signal_path} ({key}={val}): {msg}")
