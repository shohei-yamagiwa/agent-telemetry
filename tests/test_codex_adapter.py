import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_telemetry.adapters.codex import parse_codex_rollout


class CodexAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_lines(self, name: str, items: list[object]) -> Path:
        p = self.dir / name
        with p.open("w", encoding="utf-8") as f:
            for item in items:
                f.write((item if isinstance(item, str) else json.dumps(item)) + "\n")
        return p

    def test_normal_completed_session(self) -> None:
        p = self._write_lines(
            "rollout-ok.jsonl",
            [
                {
                    "timestamp": "2026-12-16T09:00:00Z",
                    "type": "session_meta",
                    "payload": {"id": "sid-ok", "session_id": "sid-ok", "cwd": "D:\\dendrite", "source": "vscode"},
                },
                {
                    "timestamp": "2026-12-16T09:00:01Z",
                    "type": "turn_context",
                    "payload": {"model": "gpt-6.3-astra", "effort": "persistent", "approval_policy": "never"},
                },
                {
                    "timestamp": "2026-12-16T09:00:02Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Read Art/Flint/Work/TASK_BRIEF.md for STEP 04."}],
                    },
                },
                {
                    "timestamp": "2026-12-16T09:00:03Z",
                    "type": "response_item",
                    "payload": {"type": "custom_tool_call", "name": "exec", "input": '{"yield_time_ms": 500}'},
                },
                {
                    "timestamp": "2026-12-16T09:00:04Z",
                    "type": "response_item",
                    "payload": {
                        "type": "custom_tool_call_output",
                        "output": [{"type": "input_image", "image_url": "data:..."}, {"type": "input_text", "text": "Warning: truncated output"}],
                    },
                },
                {
                    "timestamp": "2026-12-16T09:00:05Z",
                    "type": "token_usage_record",
                    "payload": {
                        "turn_id": "t1",
                        "model": "gpt-6.3-astra",
                        "usage": {"input_tokens": 50000, "cached_input_tokens": 45000, "output_tokens": 300, "reasoning_output_tokens": 50},
                    },
                },
                {
                    "timestamp": "2026-12-16T09:00:06Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "rate_limits": {"primary": {"used_percent": 10.0}, "secondary": {"used_percent": 50.0}, "credits": {"balance": "6.0"}},
                    },
                },
                {
                    "timestamp": "2026-12-16T09:05:00Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "rate_limits": {"primary": {"used_percent": 15.0}, "secondary": {"used_percent": 51.0}, "credits": {"balance": "6.0"}},
                    },
                },
                {"timestamp": "2026-12-16T09:05:01Z", "type": "event_msg", "payload": {"type": "task_complete"}},
            ],
        )
        ev = parse_codex_rollout(p)
        self.assertEqual(ev.attributes["schema_status"], "ok")
        self.assertEqual(ev.attributes["status"], "ok")
        self.assertEqual(ev.attributes["asset"], "Flint")
        self.assertEqual(ev.attributes["step"], "STEP 04")
        self.assertEqual(ev.body["polling_calls"], 1)
        self.assertEqual(ev.body["image_count"], 1)
        self.assertEqual(ev.body["truncation_count"], 1)
        self.assertEqual(ev.body["quota_5h_delta_pct"], 5.0)
        self.assertEqual(ev.body["duration_sec"], 301.0)

    def test_unclosed_session_without_task_complete_still_emits(self) -> None:
        p = self._write_lines(
            "rollout-unclosed.jsonl",
            [
                {"timestamp": "2026-12-16T09:00:00Z", "type": "session_meta", "payload": {"id": "sid-open"}},
                {"timestamp": "2026-12-16T09:00:01Z", "type": "turn_context", "payload": {"model": "gpt-6.3-astra"}},
                {
                    "timestamp": "2026-12-16T09:00:02Z",
                    "type": "token_usage_record",
                    "payload": {"usage": {"input_tokens": 20000, "cached_input_tokens": 10000, "output_tokens": 100, "reasoning_output_tokens": 0}},
                },
                {
                    "timestamp": "2026-12-16T09:00:03Z",
                    "type": "event_msg",
                    "payload": {"type": "token_count", "rate_limits": {"primary": {"used_percent": 1.0}}},
                },
            ],
        )
        ev = parse_codex_rollout(p)
        self.assertEqual(ev.attributes["status"], "in_progress_or_unclosed")
        self.assertEqual(ev.attributes["schema_status"], "ok")

    def test_schema_drift_emits_degraded_and_error_metric(self) -> None:
        p = self._write_lines(
            "rollout-drift.jsonl",
            [
                {"timestamp": "2026-12-16T09:00:00Z", "type": "session_meta", "payload": {"id": "sid-drift"}},
                {"timestamp": "2026-12-16T09:00:01Z", "type": "unknown_new_usage_format", "payload": {"tokens": 999}},
            ],
        )
        ev = parse_codex_rollout(p)
        self.assertEqual(ev.attributes["schema_status"], "degraded")
        self.assertEqual(ev.severity, "WARN")
        self.assertIn("token_usage", ev.body["missing_fields"])
        metric_names = [m.name for m in ev.metrics]
        self.assertIn("telemetry_schema_errors_total", metric_names)

    def test_corrupt_file_emits_broken_and_error_metric(self) -> None:
        p = self._write_lines("rollout-broken.jsonl", ["not json {", "also broken"])
        ev = parse_codex_rollout(p)
        self.assertEqual(ev.attributes["schema_status"], "broken")
        self.assertEqual(ev.severity, "ERROR")
        self.assertIn("telemetry_schema_errors_total", [m.name for m in ev.metrics])


if __name__ == "__main__":
    unittest.main()
