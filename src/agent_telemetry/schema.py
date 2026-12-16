"""Canonical vendor-neutral telemetry schema and cardinality guards."""
from __future__ import annotations

import socket
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

# Strict allowlist for Prometheus metric labels to prevent 10k-series blowup.
# High-cardinality identifiers (session_id, task_id, worktree_id, paths) belong ONLY in Logs.
ALLOWED_METRIC_LABELS: frozenset[str] = frozenset(
    {
        "project",
        "env",
        "service_name",
        "agent_runtime",
        "agent_model",
        "agent_mode",
        "step_category",
        "tool_family",
        "mode",
        "status",
        "token_type",
        "window",
        "schema_status",
        "orchestrator",
    }
)


def now_unix_ns() -> int:
    return time.time_ns()


def sanitize_metric_labels(labels: dict[str, Any]) -> dict[str, str]:
    """Filter labels strictly to ALLOWED_METRIC_LABELS and stringify values."""
    clean: dict[str, str] = {}
    for k, v in labels.items():
        if k in ALLOWED_METRIC_LABELS and v is not None and str(v) != "":
            clean[k] = str(v)
    return clean


@dataclass
class MetricPoint:
    """Single discrete metric measurement safe for Prometheus counters/gauges."""

    name: str
    value: float
    kind: str = "gauge"  # "counter" | "gauge"
    unit: str = "1"
    labels: dict[str, str] = field(default_factory=dict)
    timestamp_ns: int | None = None

    def __post_init__(self) -> None:
        if self.kind not in ("counter", "gauge"):
            raise ValueError(f"Unsupported metric kind: {self.kind}")
        self.labels = sanitize_metric_labels(self.labels)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "value": float(self.value),
            "kind": self.kind,
            "unit": self.unit,
            "labels": dict(self.labels),
            "timestamp_ns": self.timestamp_ns,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MetricPoint:
        return cls(
            name=str(data["name"]),
            value=float(data["value"]),
            kind=str(data.get("kind", "gauge")),
            unit=str(data.get("unit", "1")),
            labels=dict(data.get("labels") or {}),
            timestamp_ns=data.get("timestamp_ns"),
        )


@dataclass
class TelemetryEvent:
    """Vendor-neutral telemetry event emitted to Spool and OTLP Logs/Metrics."""

    event_name: str
    resource: dict[str, str]
    body: dict[str, Any]
    attributes: dict[str, Any] = field(default_factory=dict)
    metrics: list[MetricPoint] = field(default_factory=list)
    severity: str = "INFO"
    timestamp_ns: int = field(default_factory=now_unix_ns)
    event_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    schema_version: str = "1.0"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "event_name": self.event_name,
            "timestamp_ns": int(self.timestamp_ns),
            "severity": self.severity,
            "resource": dict(self.resource),
            "attributes": dict(self.attributes),
            "body": dict(self.body),
            "metrics": [m.to_dict() for m in self.metrics],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TelemetryEvent:
        return cls(
            schema_version=str(data.get("schema_version", "1.0")),
            event_id=str(data.get("event_id") or uuid.uuid4().hex),
            event_name=str(data["event_name"]),
            timestamp_ns=int(data.get("timestamp_ns") or now_unix_ns()),
            severity=str(data.get("severity", "INFO")),
            resource={str(k): str(v) for k, v in (data.get("resource") or {}).items()},
            attributes=dict(data.get("attributes") or {}),
            body=dict(data.get("body") or {}),
            metrics=[MetricPoint.from_dict(m) for m in (data.get("metrics") or [])],
        )


def build_resource(
    *,
    project: str,
    env: str = "dev",
    service_name: str = "agent-session",
    agent_runtime: str = "unknown",
    agent_model: str | None = None,
    agent_mode: str | None = None,
) -> dict[str, str]:
    res: dict[str, str] = {
        "project": project,
        "env": env,
        "service.name": service_name,
        "agent.runtime": agent_runtime,
        "host.name": socket.gethostname(),
    }
    if agent_model:
        res["agent.model"] = agent_model
    if agent_mode:
        res["agent.mode"] = agent_mode
    return res
