import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_telemetry.adapters.antigravity import parse_antigravity_transcript
from agent_telemetry.adapters.claude import parse_claude_session


class ClaudeAndAntigravityAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_lines(self, rel_path: str, items: list[object]) -> Path:
        p = self.root / rel_path
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("w", encoding="utf-8") as f:
            for item in items:
                f.write((item if isinstance(item, str) else json.dumps(item)) + "\n")
        return p

    def test_claude_session_with_cost_state_and_dedup_usage(self) -> None:
        p = self._write_lines(
            "D--dendrite/sid-cl-1.jsonl",
            [
                {
                    "type": "relocated",
                    "relocatedCwd": "D:\\dendrite",
                    "sessionId": "sid-cl-1",
                },
                {
                    "type": "user",
                    "timestamp": "2026-12-16T08:00:00Z",
                    "permissionMode": "auto",
                    "message": {"role": "user", "content": "Inspect Art/Flint/Work/TASK_BRIEF.md for STEP 03-A"},
                },
                # Duplicate message.id streaming chunks -> deduped to 1 roundtrip
                {
                    "type": "assistant",
                    "timestamp": "2026-12-16T08:00:05Z",
                    "message": {
                        "id": "msg_1",
                        "model": "claude-opus-5-5",
                        "usage": {"input_tokens": 100, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 5000, "output_tokens": 50},
                        "content": [{"type": "tool_use", "id": "tu_1", "name": "Bash"}],
                    },
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-12-16T08:00:06Z",
                    "message": {
                        "id": "msg_1",
                        "model": "claude-opus-5-5",
                        "usage": {"input_tokens": 100, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 5000, "output_tokens": 200},
                        "content": [{"type": "tool_use", "id": "tu_1", "name": "Bash"}, {"type": "tool_use", "id": "tu_2", "name": "Read"}],
                    },
                },
                {"type": "system", "subtype": "compact_boundary", "timestamp": "2026-12-16T08:01:00Z"},
                {
                    "type": "cost-state",
                    "sessionId": "sid-cl-1",
                    "totalCostUSD": 1.25,
                    "totalLinesAdded": 40,
                    "totalLinesRemoved": 5,
                    "modelUsage": {
                        "claude-opus-5-5": {
                            "inputTokens": 120,
                            "cacheCreationInputTokens": 1000,
                            "cacheReadInputTokens": 5000,
                            "outputTokens": 200,
                            "thinkingTokens": 80,
                            "costUSD": 1.25,
                        }
                    },
                },
            ],
        )
        ev = parse_claude_session(p)
        self.assertEqual(ev.resource["agent.runtime"], "claude_code")
        self.assertEqual(ev.resource["agent.model"], "claude-opus-5-5")
        self.assertEqual(ev.attributes["schema_status"], "ok")
        self.assertEqual(ev.attributes["asset"], "Flint")
        self.assertEqual(ev.attributes["step"], "STEP 03-A")
        self.assertEqual(ev.body["api_roundtrips"], 1)
        self.assertEqual(ev.body["exec_calls"], 1)
        self.assertEqual(ev.body["other_tool_calls"], 1)
        self.assertEqual(ev.body["compactions"], 1)
        self.assertEqual(ev.body["cost_usd"], 1.25)
        self.assertEqual(ev.body["ctx_mean"], 6100.0)
        self.assertIn("agent_session_cost_usd", [m.name for m in ev.metrics])

    def test_claude_schema_drift_emits_degraded(self) -> None:
        p = self._write_lines(
            "D--dendrite/sid-cl-drift.jsonl",
            [{"type": "user", "timestamp": "2026-12-16T08:00:00Z", "message": {"content": "hello"}}],
        )
        ev = parse_claude_session(p)
        self.assertEqual(ev.attributes["schema_status"], "degraded")
        self.assertEqual(ev.severity, "WARN")
        self.assertIn("telemetry_schema_errors_total", [m.name for m in ev.metrics])

    def test_antigravity_transcript_prefers_full_and_counts_checkpoints(self) -> None:
        # Write both transcript.jsonl (truncated) and transcript_full.jsonl (complete)
        self._write_lines(
            "conv-123/.system_generated/logs/transcript.jsonl",
            [
                {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-16T10:00:00Z", "content": "Check Flint"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-16T10:00:05Z",
                    "model": "gemini-4-hydrogen-high",
                    "input_tokens": 1000,
                    "cache_read_tokens": 9000,
                    "output_tokens": 150,
                    "truncated_fields": ["tool_calls"],
                },
            ],
        )
        full_p = self._write_lines(
            "conv-123/.system_generated/logs/transcript_full.jsonl",
            [
                {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-16T10:00:00Z", "content": "Check Art/Flint/Work/TASK_BRIEF.md for STEP 04"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-16T10:00:05Z",
                    "model": "gemini-4-hydrogen-high",
                    "input_tokens": 1000,
                    "cache_read_tokens": 9000,
                    "output_tokens": 150,
                    "tool_calls": [
                        {"name": "run_command", "args": {"CommandLine": "dir D:\\dendrite\\Art\\Flint"}},
                        {"name": "read_file", "args": {"Path": "D:\\dendrite\\Art\\Flint\\Work\\TASK_BRIEF.md"}},
                    ],
                },
                {
                    "step_index": 2,
                    "type": "CHECKPOINT",
                    "created_at": "2026-12-16T10:01:00Z",
                    "input_tokens": 500,
                    "cache_read_tokens": 9500,
                    "output_tokens": 400,
                },
            ],
        )
        # Make sure passing transcript.jsonl picks up transcript_full.jsonl
        short_p = full_p.with_name("transcript.jsonl")
        ev = parse_antigravity_transcript(short_p)
        self.assertEqual(ev.event_id, "antigravity:conv-123")
        self.assertEqual(ev.resource["agent.runtime"], "antigravity")
        self.assertEqual(ev.resource["agent.model"], "gemini-4-hydrogen-high")
        self.assertEqual(ev.resource["project"], "dendrite")
        self.assertEqual(ev.attributes["asset"], "Flint")
        self.assertEqual(ev.attributes["step"], "STEP 04")
        self.assertEqual(ev.attributes["schema_status"], "ok")
        self.assertEqual(ev.body["turns"], 1)
        self.assertEqual(ev.body["api_roundtrips"], 2)
        self.assertEqual(ev.body["compactions"], 1)
        self.assertEqual(ev.body["compaction_input_tokens"], 10000)
        self.assertEqual(ev.body["input_tokens"], 20000)
        self.assertEqual(ev.body["cached_input_tokens"], 18500)
        self.assertEqual(ev.body["exec_calls"], 1)
        self.assertEqual(ev.body["other_tool_calls"], 1)
        self.assertEqual(ev.body["ctx_mean"], 10000.0)

    def test_antigravity_broken_file_emits_error(self) -> None:
        p = self._write_lines("conv-bad/.system_generated/logs/transcript.jsonl", ["{bad json"])
        ev = parse_antigravity_transcript(p)
        self.assertEqual(ev.attributes["schema_status"], "broken")
        self.assertEqual(ev.severity, "ERROR")
        self.assertIn("telemetry_schema_errors_total", [m.name for m in ev.metrics])


if __name__ == "__main__":
    unittest.main()
