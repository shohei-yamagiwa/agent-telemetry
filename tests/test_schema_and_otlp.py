import base64
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_telemetry.config import normalize_otlp_base_url
from agent_telemetry.otlp import (
    AGGREGATION_TEMPORALITY_CUMULATIVE,
    OtlpSendError,
    _build_basic_auth,
    _check_partial_success,
    build_otlp_logs_payload,
    build_otlp_metrics_payload,
)
from agent_telemetry.schema import MetricPoint, TelemetryEvent, build_resource


class SchemaAndOtlpTests(unittest.TestCase):
    def test_cardinality_guard_strips_high_cardinality_labels(self) -> None:
        mp = MetricPoint(
            name="tool_exec_total",
            value=1.0,
            kind="counter",
            labels={
                "project": "dendrite",
                "status": "ok",
                "session_id": "secret-uuid-123",
                "file_path": "Art/Flint/Work/Flint.blend",
                "task_id": "T-999",
            },
        )
        self.assertEqual(mp.labels, {"project": "dendrite", "status": "ok"})

    def test_normalize_otlp_url(self) -> None:
        self.assertEqual(
            normalize_otlp_base_url("https://otlp-gateway-prod-ap-northeast-1.grafana.net/otlp/v1/logs/"),
            "https://otlp-gateway-prod-ap-northeast-1.grafana.net/otlp",
        )

    def test_basic_auth_header(self) -> None:
        hdr = _build_basic_auth("123456", "glc_token")
        self.assertTrue(hdr.startswith("Basic "))
        decoded = base64.b64decode(hdr.split(" ", 1)[1]).decode("utf-8")
        self.assertEqual(decoded, "123456:glc_token")

    def test_otlp_logs_and_cumulative_metrics_payload(self) -> None:
        res = build_resource(project="dendrite", env="dev", service_name="bot-worker", agent_runtime="grok_bot")
        ev = TelemetryEvent(
            event_id="evt-1",
            event_name="bot.task.lifecycle",
            timestamp_ns=1700000000_000000000,
            resource=res,
            attributes={"task_id": "t1", "status": "ok"},
            body={"duration_sec": 12.5},
        )
        logs = build_otlp_logs_payload([ev])
        self.assertEqual(len(logs["resourceLogs"]), 1)
        lr = logs["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
        self.assertEqual(lr["severityText"], "INFO")
        self.assertIn("duration_sec", lr["body"]["stringValue"])

        metrics = build_otlp_metrics_payload(
            [
                {
                    "resource": res,
                    "name": "agent_emit_events_total",
                    "kind": "counter",
                    "unit": "1",
                    "value": 3.0,
                    "labels": {"project": "dendrite", "status": "ok"},
                    "timestamp_ns": 1700000005_000000000,
                    "start_time_ns": 1700000000_000000000,
                }
            ]
        )
        m = metrics["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]
        self.assertEqual(m["sum"]["aggregationTemporality"], AGGREGATION_TEMPORALITY_CUMULATIVE)
        self.assertTrue(m["sum"]["isMonotonic"])
        self.assertEqual(m["sum"]["dataPoints"][0]["asDouble"], 3.0)

    def test_partial_success_rejection_raises(self) -> None:
        _check_partial_success("v1/logs", '{"partialSuccess":{"rejectedLogRecords":0}}')
        with self.assertRaises(OtlpSendError):
            _check_partial_success(
                "v1/logs",
                '{"partialSuccess":{"rejectedLogRecords":"1","errorMessage":"too old"}}',
            )


if __name__ == "__main__":
    unittest.main()
